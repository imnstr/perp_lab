"""liq_map — forced-flow signal from the public position ledger.

The public liquidation tape (where a venue has one) shows the fire. The ledger
also shows how much fuel is left: USD of positions whose liquidation level sits
just beyond the current price. Two states are derived from "burnt vs left":

  exhaustion  A material amount of one side was just swept (levels crossed in
              the last `sweep_window_s`), price was displaced in that direction,
              the crossings have paused, and little is left within
              `fuel_band_bps` ahead  →  the forced flow is spent, fade the move.
              This is the traded leg.

  ignition    Levels are being crossed right now AND a material amount still
              sits within `ignite_band_bps` ahead  →  the cascade has fuel.
              Logged with forward markouts (shadow); traded only if
              `trade_ignition` is set. Its other job is to veto fades.

`decide()` is a pure function of one feature row, so the live signal and the
replay harness (src/backtest/liqmap_study.py) run identical logic.

Every threshold below is a prior written down before any outcome data existed.
None of them has been fitted. See research/STRATEGY_V2.md for the kill criteria.
"""
from __future__ import annotations

import math
import statistics
import time
from dataclasses import dataclass, field, fields
from typing import Callable

from .base import BaseSignal, SignalValue


@dataclass(frozen=True)
class LiqMapParams:
    sweep_window_s:    int   = 300      # one of position_ledger.SWEEP_WINDOWS_S
    sweep_min_usd:     float = 50_000.0 # absolute floor for "material"
    sweep_min_v5:      float = 0.15     # swept >= 15% of the median 5-min volume
    fuel_band_bps:     int   = 100      # look-ahead for "what is left" (BANDS_BPS)
    exhaust_ratio:     float = 0.5      # left <= 0.5 x burnt
    disp_sigma:        float = 1.5      # 5-min move >= 1.5 sigma toward the swept side
    quiet_s:           float = 20.0     # no new crossing for this long
    ignite_band_bps:   int   = 50
    ignite_min_v5:     float = 0.5      # fuel within the band >= 50% of median 5-min volume
    ignite_disp_sigma: float = 1.0
    ignite_recent_s:   float = 60.0     # a crossing within this long = cascade is live
    min_coverage:      float = 0.30     # ledger must see this share of OI on the side
    max_ledger_lag_s:  float = 20.0     # row unusable if the last map scan is older
    hold_s:            float = 180.0    # how long an event keeps the signal non-zero
    cooldown_s:        float = 900.0    # one event per symbol/kind/direction per window

    @classmethod
    def from_obj(cls, obj) -> "LiqMapParams":
        """Build from any object/dict carrying a subset of the field names."""
        kw = {}
        for f in fields(cls):
            v = obj.get(f.name) if isinstance(obj, dict) else getattr(obj, f.name, None)
            if v is not None:
                kw[f.name] = type(f.default)(v)
        return cls(**kw)


@dataclass(frozen=True)
class Decision:
    kind:      str      # "exhaustion" | "ignition"
    direction: int      # trade direction: +1 long, -1 short
    strength:  float    # 0.75 .. 1.0
    side:      str      # "dn" (longs swept / at risk) | "up" (shorts)
    burnt_usd: float
    left_usd:  float


@dataclass
class LiqMapEvent:
    ts:        float
    symbol:    str
    decision:  Decision
    px0:       float
    row:       dict = field(default_factory=dict)


def decide(row: dict | None, p: LiqMapParams) -> tuple[Decision | None, str]:
    """(decision, reason). `reason` says why nothing fired — it goes to the
    signal meta so a silent signal is diagnosable from the DB."""
    if not row:
        return None, "no_ledger"
    lag = row.get("ledger_lag_s")
    if lag is None or lag > p.max_ledger_lag_s:      # 0.0 is a valid (fresh) lag
        return None, "ledger_lag"
    v5 = row.get("v5_med") or 0.0
    sigma5 = row.get("sigma_5m") or 0.0
    ret = row.get("ret_300")
    if v5 <= 0 or sigma5 <= 0 or ret is None:
        return None, "no_market_stats"

    sweep_thr  = max(p.sweep_min_usd, p.sweep_min_v5 * v5)
    ignite_thr = max(p.sweep_min_usd, p.ignite_min_v5 * v5)
    reason = "quiet"
    for side, move_sign, cov_key in (("dn", -1, "cov_long"), ("up", +1, "cov_short")):
        burnt = row.get(f"swept_{side}_{p.sweep_window_s}") or 0.0
        near  = row.get(f"fuel_{side}_{p.ignite_band_bps}") or 0.0
        if burnt <= 0 and near < ignite_thr:
            continue
        cov = row.get(cov_key)
        if cov is None or cov < p.min_coverage:
            reason = "low_coverage"
            continue
        left = row.get(f"fuel_{side}_{p.fuel_band_bps}") or 0.0
        age  = row.get(f"last_sweep_age_{side}")
        move = ret * move_sign          # > 0: price moved toward this side's levels

        if (near >= ignite_thr and move >= p.ignite_disp_sigma * sigma5
                and age is not None and age <= p.ignite_recent_s):
            s = 0.75 + 0.25 * min(1.0, near / (3.0 * ignite_thr))
            return Decision("ignition", move_sign, s, side, burnt, near), "ignition"

        if burnt < sweep_thr:
            reason = "sweep_small"
        elif move < p.disp_sigma * sigma5:
            reason = "no_displacement"
        elif near >= ignite_thr or left > p.exhaust_ratio * burnt:
            reason = "fuel_left"
        elif age is None or age < p.quiet_s:
            reason = "still_sweeping"
        else:
            s = 0.75 + 0.25 * min(1.0, burnt / (3.0 * sweep_thr))
            return Decision("exhaustion", -move_sign, s, side, burnt, left), "exhaustion"
    return None, reason


def _round_row(row: dict) -> dict:
    out = {}
    for k, v in row.items():
        if isinstance(v, float):
            out[k] = round(v) if abs(v) >= 1000 else round(v, 6)
        else:
            out[k] = v
    return out


class LiqMap(BaseSignal):
    name = "liq_map"

    def __init__(self, params: LiqMapParams | None = None, trade_ignition: bool = False,
                 min_update_s: float = 2.0):
        self.params = params or LiqMapParams()
        self.trade_ignition = trade_ignition
        self.min_update_s = min_update_s
        self.listeners: list[Callable[[LiqMapEvent], None]] = []
        self._active: dict[str, LiqMapEvent] = {}
        self._last_fire: dict[tuple[str, str, int], float] = {}
        self._last_row: dict[str, dict] = {}
        self._last_reason: dict[str, str] = {}
        self._last_update: dict[str, float] = {}
        self._v5_cache: dict[str, tuple[float, float]] = {}
        self._sigma_cache: dict[str, tuple[float, float]] = {}

    def on_config_change(self, cfg) -> None:
        lm = getattr(cfg, "liq_map", None)
        if lm is not None:
            self.params = LiqMapParams.from_obj(lm)
            self.trade_ignition = bool(getattr(lm, "trade_ignition", False))

    # ─── feature row ─────────────────────────────────────────────────────

    def _v5_median(self, symbol: str, market_state, now: float) -> float:
        cached = self._v5_cache.get(symbol)
        if cached and now - cached[0] < 300.0:
            return cached[1]
        candles = market_state.candles(symbol, "5m", n=289)
        vols = [c.volume * c.close for c in candles[:-1] if c.volume > 0]   # drop the open bar
        v5 = statistics.median(vols) if len(vols) >= 12 else 0.0
        self._v5_cache[symbol] = (now, v5)
        return v5

    def _sigma_5m(self, symbol: str, market_state, now: float) -> float:
        """Volatility of one 5-minute return, bipower (jump-robust), from the
        last 4h of 5m candles.

        Deliberately not market_state.realized_volatility(): that reads 1m
        candles, the boot-time prefetch returns none of those (the venue keeps
        ~5000 and the prefetch asks for 14 days back), and until an hour of
        live 1m bars exists it silently falls back to an HOURLY-return figure —
        roughly 8x too large for this use. 5m candles are warm from boot."""
        cached = self._sigma_cache.get(symbol)
        if cached and now - cached[0] < 60.0:
            return cached[1]
        # volume > 0 drops the flat bars the candle buffer inserts for feed gaps;
        # counting them as "zero return" would shrink sigma and with it the
        # displacement threshold right after an outage
        closes = [c.close for c in market_state.candles(symbol, "5m", n=300)[:-1]
                  if c.close > 0 and c.volume > 0][-49:]
        rets = [abs(math.log(closes[i] / closes[i - 1])) for i in range(1, len(closes))]
        sigma = 0.0
        if len(rets) >= 12:
            bpv = (math.pi / 2.0) * sum(rets[i - 1] * rets[i] for i in range(1, len(rets)))
            sigma = math.sqrt(bpv / (len(rets) - 1))
        self._sigma_cache[symbol] = (now, sigma)
        return sigma

    def build_row(self, symbol: str, market_state, now: float) -> dict | None:
        ledger = getattr(market_state, "position_ledger", None)
        if ledger is None:
            return None
        ctx = market_state.ctx_store.last(symbol)
        mark = (ctx.mark_px if ctx else None) or market_state.last_price(symbol)
        if not mark:
            return None
        ledger.on_mark(symbol, mark, now)
        row = ledger.features(symbol, now, oi_base=(ctx.open_interest if ctx else None))
        if row is None:
            return None
        mid = market_state.mid(symbol) or market_state.last_price(symbol) or mark
        chg = market_state.price_change_pct(symbol, 5)
        bid_usd, ask_usd = market_state.depth(symbol, 20)
        row.update({
            "ts": now,
            "mid": mid,
            "ledger_lag_s": now - row["ledger_ts"],
            "v5_med": self._v5_median(symbol, market_state, now),
            "sigma_5m": self._sigma_5m(symbol, market_state, now),
            "ret_300": (chg / 100.0) if chg is not None else None,
            "premium": ctx.premium if ctx else None,
            "oi_usd": (ctx.open_interest * mark) if ctx else None,
            "depth_bid": bid_usd, "depth_ask": ask_usd,
            "last_sweep_age_dn": ledger.last_sweep_age(symbol, "long", now),
            "last_sweep_age_up": ledger.last_sweep_age(symbol, "short", now),
        })
        return row

    # ─── state machine ───────────────────────────────────────────────────

    def update(self, symbol: str, market_state, now: float | None = None) -> LiqMapEvent | None:
        """Recompute the row and fire at most one event. Safe to call often."""
        now = time.time() if now is None else now
        self._last_update[symbol] = now
        row = self.build_row(symbol, market_state, now)
        dec, reason = decide(row, self.params)
        self._last_reason[symbol] = reason
        if row is not None:
            self._last_row[symbol] = row
        if dec is None:
            return None
        key = (symbol, dec.kind, dec.direction)
        if now - self._last_fire.get(key, 0.0) < self.params.cooldown_s:
            self._last_reason[symbol] = "cooldown"
            return None
        self._last_fire[key] = now
        ev = LiqMapEvent(ts=now, symbol=symbol, decision=dec,
                         px0=row["mid"], row=_round_row(row))
        self._active[symbol] = ev        # an ignition replaces (and so cancels) a fade
        for cb in self.listeners:
            try:
                cb(ev)
            except Exception:
                pass
        return ev

    def last_row(self, symbol: str) -> dict | None:
        return self._last_row.get(symbol)

    def active_event(self, symbol: str, now: float | None = None) -> LiqMapEvent | None:
        now = time.time() if now is None else now
        ev = self._active.get(symbol)
        if ev is None or now - ev.ts > self.params.hold_s:
            return None
        return ev

    async def compute(self, symbol: str, market_state) -> SignalValue:
        """Idempotent: the combiner may call this several times per tick."""
        now = time.time()
        if now - self._last_update.get(symbol, 0.0) >= self.min_update_s:
            self.update(symbol, market_state, now)
        row = self._last_row.get(symbol)
        meta: dict = {"reason": self._last_reason.get(symbol, "no_ledger")}
        if row:
            p = self.params
            meta.update({
                "cov_long": row.get("cov_long"), "cov_short": row.get("cov_short"),
                "swept_dn": row.get(f"swept_dn_{p.sweep_window_s}"),
                "swept_up": row.get(f"swept_up_{p.sweep_window_s}"),
                "fuel_dn": row.get(f"fuel_dn_{p.fuel_band_bps}"),
                "fuel_up": row.get(f"fuel_up_{p.fuel_band_bps}"),
            })
        ev = self.active_event(symbol, now)
        if ev is None:
            return SignalValue(self.name, 0.0, meta)
        d = ev.decision
        meta.update({"event": d.kind, "event_age_s": round(now - ev.ts, 1),
                     "burnt_usd": round(d.burnt_usd), "left_usd": round(d.left_usd)})
        if d.kind == "ignition" and not self.trade_ignition:
            meta["reason"] = "ignition_shadow_only"
            return SignalValue(self.name, 0.0, meta)
        return SignalValue(self.name, d.direction * d.strength, meta)
