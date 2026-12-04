"""Paper book for the trend rule (src/strategy/trend_core.py).

Its own virtual account, separate from the scalp book: it never touches
SharedState, the combiner or the router. Once a day, after the venue's daily
bar has closed, it asks the same two functions the backtest uses what to hold
and trades the difference at the current mid with the same cost assumption.

    daily  : completed 1d candles → trend_targets() → apply_band() → paper trades
    hourly : funding accrual at the current hourly rate, equity snapshot

Which daily bar is complete is read off the venue's own bar times (the newest
bar returned is the one still forming), so a host clock that is hours off
cannot make it trade on an unfinished bar. The host clock only sets the request
window, with two days of slack either side.

Tables: trend_state, trend_positions, trend_trades, trend_equity.
Report: python -m src.backtest.trend_report --db db/perp_lab_scalp.db
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

import httpx
import numpy as np
import pandas as pd

from .trend_core import TrendParams, apply_band, trend_targets

log = logging.getLogger("perp_lab.trend")

DAY_MS = 86_400_000


@dataclass
class TrendPosition:
    coin:   str
    units:  float        # signed, base units
    avg_px: float


class TrendBook:
    def __init__(self, db, market_state, coins: list[str], endpoint: str,
                 params: TrendParams | None = None, equity_usd: float = 1000.0,
                 fee_bps: float = 5.0, min_trade_usd: float = 10.0,
                 history_days: int = 120, client: httpx.AsyncClient | None = None):
        self.db = db
        self.ms = market_state
        self.coins = list(coins)
        self._info_url = endpoint.rstrip("/") + "/info"
        self.params = params or TrendParams()
        self.start_equity = equity_usd
        self.fee_bps = fee_bps
        self.min_trade_usd = min_trade_usd
        self.history_days = history_days
        self._client = client or httpx.AsyncClient(timeout=20)

        self.positions: dict[str, TrendPosition] = {}
        self.realized = 0.0          # closed-trade P&L
        self.fees = 0.0
        self.funding = 0.0           # + = received
        self.peak_equity = equity_usd
        self.last_day_ms = 0         # open time of the last daily bar acted on
        self.last_funding_hour = 0
        self._last_day_check = 0.0
        self._last_snapshot = 0.0
        self.last_targets: dict[str, float] = {}

    # ─── accounting ──────────────────────────────────────────────────────

    def _px(self, coin: str) -> float | None:
        return self.ms.mid(coin) or self.ms.last_price(coin)

    def unrealized(self) -> float:
        total = 0.0
        for p in self.positions.values():
            px = self._px(p.coin) or p.avg_px
            total += p.units * (px - p.avg_px)
        return total

    def equity(self) -> float:
        return self.start_equity + self.realized + self.unrealized() - self.fees + self.funding

    def weights(self, equity: float | None = None) -> dict[str, float]:
        eq = self.equity() if equity is None else equity
        out = {}
        for c in self.coins:
            p = self.positions.get(c)
            px = self._px(c)
            out[c] = (p.units * px / eq) if (p and px and eq > 0) else 0.0
        return out

    def _fill(self, coin: str, d_units: float, px: float, reason: str) -> dict:
        """Apply a paper fill at `px`. Fee is charged on the traded notional."""
        notional = abs(d_units) * px
        fee = notional * self.fee_bps / 10_000.0
        self.fees += fee
        pos = self.positions.get(coin)
        if pos is None:
            self.positions[coin] = TrendPosition(coin, d_units, px)
        else:
            new_units = pos.units + d_units
            if pos.units * d_units >= 0:                       # adding
                pos.avg_px = (pos.avg_px * abs(pos.units) + px * abs(d_units)) / abs(new_units)
                pos.units = new_units
            else:                                              # reducing / flipping
                closed = min(abs(d_units), abs(pos.units))
                self.realized += closed * (px - pos.avg_px) * (1 if pos.units > 0 else -1)
                if abs(new_units) < 1e-12:
                    del self.positions[coin]
                elif new_units * pos.units < 0:                # flipped through zero
                    pos.units, pos.avg_px = new_units, px
                else:
                    pos.units = new_units
        return {"ts": time.time(), "coin": coin, "side": "buy" if d_units > 0 else "sell",
                "units": abs(d_units), "px": px, "notional": notional, "fee": fee,
                "reason": reason}

    # ─── data ────────────────────────────────────────────────────────────

    async def _daily_closes(self, coin: str, end_ms: int) -> list[tuple[int, float]]:
        r = await self._client.post(self._info_url, json={
            "type": "candleSnapshot",
            "req": {"coin": coin, "interval": "1d",
                    "startTime": end_ms - (self.history_days + 4) * DAY_MS, "endTime": end_ms}})
        r.raise_for_status()
        return [(int(c["t"]), float(c["c"])) for c in (r.json() or [])]

    async def _completed_panel(self, now: float) -> tuple[int, pd.DataFrame] | None:
        """(open time of the last COMPLETED daily bar, closes panel up to it).
        The newest bar the venue returns is still forming and is dropped; the
        venue's own bar times decide what "completed" means. Returns an empty
        panel when that bar was already acted on."""
        end_ms = int(now * 1000) + 2 * DAY_MS
        anchor = await self._daily_closes(self.coins[0], end_ms)
        if len(anchor) < 2:
            return None
        last_completed = anchor[-2][0]
        if last_completed <= self.last_day_ms:
            return last_completed, pd.DataFrame()
        series = {self.coins[0]: dict(anchor[:-1])}
        for coin in self.coins[1:]:
            rows = await self._daily_closes(coin, end_ms)
            series[coin] = {t: c for t, c in rows if t <= last_completed}
        panel = pd.DataFrame(series).sort_index()
        return last_completed, panel

    # ─── decisions ───────────────────────────────────────────────────────

    async def rebalance(self, panel: pd.DataFrame, day_ms: int) -> list[dict]:
        """One daily decision. Same two calls as the backtest."""
        tgt_row = trend_targets(panel, self.params).iloc[-1]
        eq = self.equity()
        if eq <= 0:
            log.warning("[trend] equity <= 0 — book is closed")
            return []
        held = self.weights(eq)
        cols = [c for c in self.coins if self._px(c)]
        target = np.array([float(tgt_row.get(c, 0.0)) for c in cols])
        held_w = np.array([held[c] for c in cols])
        new_w = apply_band(target, held_w, self.params.band)
        trades = []
        for c, tw, hw, nw in zip(cols, target, held_w, new_w):
            self.last_targets[c] = float(tw)
            d_usd = (nw - hw) * eq
            if abs(d_usd) < max(self.min_trade_usd, 1e-9):
                continue
            px = self._px(c)
            reason = "flip" if np.sign(tw) != np.sign(hw) else "resize"
            trades.append(self._fill(c, d_usd / px, px, reason))
        self.last_day_ms = day_ms
        await self.db.trend_record_trades(trades)
        await self._persist()
        day = time.strftime("%Y-%m-%d", time.gmtime(day_ms / 1000))
        log.info(f"[trend] day {day}: equity=${self.equity():.2f} trades={len(trades)} "
                 + " ".join(f"{c}:{self.weights()[c]:+.2f}" for c in self.coins))
        return trades

    def accrue_funding(self, now: float) -> None:
        """The venue charges funding every hour on the hour. Uses the current
        hourly rate from the live context feed; + rate = longs pay."""
        hour = int(now // 3600)
        if self.last_funding_hour == 0:
            self.last_funding_hour = hour
            return
        missed = hour - self.last_funding_hour
        if missed <= 0:
            return
        missed = min(missed, 24)          # after a long outage do not invent a week of funding
        for p in self.positions.values():
            ctx = self.ms.ctx_store.last(p.coin)
            px = self._px(p.coin)
            if ctx is None or not px:
                continue
            self.funding -= p.units * px * ctx.funding * missed
        self.last_funding_hour = hour

    async def tick(self, now: float | None = None) -> list[dict]:
        """Call every few minutes. Cheap unless a new daily bar has closed."""
        now = time.time() if now is None else now
        self.accrue_funding(now)
        trades: list[dict] = []
        # one small request every 10 minutes to see whether a daily bar closed
        if now - self._last_day_check >= 600.0:
            self._last_day_check = now
            try:
                res = await self._completed_panel(now)
                if res is not None:
                    day_ms, panel = res
                    if len(panel) >= self.params.lookback_days + 2:
                        trades = await self.rebalance(panel, day_ms)
            except Exception as e:
                log.warning(f"[trend] daily check failed: {type(e).__name__}: {e}")
        if now - self._last_snapshot >= 3600.0:
            self._last_snapshot = now
            eq = self.equity()
            self.peak_equity = max(self.peak_equity, eq)
            w = self.weights(eq)
            await self.db.trend_snapshot(
                ts=int(now), equity=eq, gross=sum(abs(x) for x in w.values()) * eq,
                net=sum(w.values()) * eq, realized=self.realized,
                unrealized=self.unrealized(), fees=self.fees, funding=self.funding)
            await self._persist()
        return trades

    # ─── persistence ─────────────────────────────────────────────────────

    async def _persist(self) -> None:
        await self.db.trend_save_state(
            json.dumps({"realized": self.realized, "fees": self.fees, "funding": self.funding,
                        "peak_equity": self.peak_equity, "last_day_ms": self.last_day_ms,
                        "last_funding_hour": self.last_funding_hour,
                        "start_equity": self.start_equity}),
            [(p.coin, p.units, p.avg_px) for p in self.positions.values()])

    async def load(self) -> None:
        state, rows = await self.db.trend_load_state()
        if state:
            s = json.loads(state)
            self.realized = float(s.get("realized", 0.0))
            self.fees = float(s.get("fees", 0.0))
            self.funding = float(s.get("funding", 0.0))
            self.peak_equity = float(s.get("peak_equity", self.start_equity))
            self.last_day_ms = int(s.get("last_day_ms", 0))
            self.last_funding_hour = int(s.get("last_funding_hour", 0))
            self.start_equity = float(s.get("start_equity", self.start_equity))
        self.positions = {c: TrendPosition(c, float(u), float(px)) for c, u, px in rows}
        if state:
            log.info(f"[trend] restored: {len(self.positions)} positions, "
                     f"realized=${self.realized:+.2f} fees=${self.fees:.2f} "
                     f"funding=${self.funding:+.2f}")

    def status(self) -> dict:
        eq = self.equity()
        w = self.weights(eq)
        return {
            "equity": round(eq, 2), "start_equity": self.start_equity,
            "return_pct": round((eq / self.start_equity - 1) * 100, 2),
            "drawdown_pct": round((eq / max(self.peak_equity, eq) - 1) * 100, 2),
            "realized": round(self.realized, 2), "unrealized": round(self.unrealized(), 2),
            "fees": round(self.fees, 2), "funding": round(self.funding, 2),
            "gross_x": round(sum(abs(x) for x in w.values()), 3),
            "net_x": round(sum(w.values()), 3),
            "weights": {c: round(x, 3) for c, x in w.items()},
            "targets": {c: round(x, 3) for c, x in self.last_targets.items()},
            "last_day": (time.strftime("%Y-%m-%d", time.gmtime(self.last_day_ms / 1000))
                         if self.last_day_ms else None),
        }

    async def aclose(self) -> None:
        await self._client.aclose()
