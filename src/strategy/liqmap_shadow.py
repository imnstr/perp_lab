"""Shadow book for liq_map.

The paper trader blends every signal into one conviction number and holds one
position per symbol, so its PnL cannot say whether THIS signal works. The
shadow book can: every liq_map event becomes a virtual trade entered at the
book mid when the event fired, and its signed markout is recorded at fixed
horizons. Nothing here places orders.

Also writes a periodic feature snapshot per symbol, which is the input of the
replay harness (src/backtest/liqmap_study.py): thresholds can be re-evaluated
offline against exactly what the live process saw.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field

from ..signals.liq_map import LiqMap, LiqMapEvent

log = logging.getLogger("perp_lab.liqmap")

HORIZONS_S: tuple[int, ...] = (60, 300, 900, 1800, 3600)


@dataclass
class _OpenEvent:
    event_id:  int
    ts:        float
    symbol:    str
    direction: int
    px0:       float
    mfe:       float = 0.0
    mae:       float = 0.0
    filled:    set = field(default_factory=set)


class LiqMapShadow:
    def __init__(self, db, signal: LiqMap, symbols: list[str],
                 snapshot_interval_s: float = 30.0, retention_days: float = 21.0):
        self.db = db
        self.signal = signal
        self.symbols = list(symbols)
        self.snapshot_interval_s = snapshot_interval_s
        self.retention_days = retention_days
        self._new: list[LiqMapEvent] = []
        self._open: list[_OpenEvent] = []
        self._last_snapshot_ts = 0.0
        self._last_prune_ts = 0.0
        self.n_events = 0
        signal.listeners.append(self._on_event)

    def _on_event(self, ev: LiqMapEvent) -> None:
        self._new.append(ev)

    async def tick(self, market_state, now: float | None = None) -> list[LiqMapEvent]:
        """Advance the signal for every symbol, persist what fired, mark open
        virtual trades, write snapshots. Returns the events fired on this tick."""
        now = time.time() if now is None else now
        for sym in self.symbols:
            try:
                self.signal.update(sym, market_state, now)
            except Exception as e:
                log.warning(f"[liqmap] update {sym} failed: {type(e).__name__}: {e}")

        fired, self._new = self._new, []
        for ev in fired:
            d = ev.decision
            eid = await self.db.liqmap_insert_event(
                ts=ev.ts, symbol=ev.symbol, kind=d.kind, direction=d.direction,
                strength=d.strength, px0=ev.px0, row=ev.row)
            self._open.append(_OpenEvent(eid, ev.ts, ev.symbol, d.direction, ev.px0))
            self.n_events += 1
            log.info(
                f"[liqmap] EVENT #{eid} {ev.symbol} {d.kind} "
                f"{'LONG' if d.direction > 0 else 'SHORT'} px0={ev.px0:.6g} "
                f"burnt=${d.burnt_usd:,.0f} left=${d.left_usd:,.0f} "
                f"ret5m={ev.row.get('ret_300')} cov={ev.row.get('cov_long')}/{ev.row.get('cov_short')}")

        await self._mark_open(market_state, now)

        if now - self._last_snapshot_ts >= self.snapshot_interval_s:
            self._last_snapshot_ts = now
            rows = []
            for sym in self.symbols:
                row = self.signal.last_row(sym)
                if not row or now - row.get("ts", 0) > self.snapshot_interval_s:
                    continue
                rows.append((int(now), sym, row.get("mark"), row.get("mid"),
                             json.dumps(_compact(row), separators=(",", ":"))))
            await self.db.liqmap_insert_snapshots(rows)

        if now - self._last_prune_ts >= 86_400.0:
            self._last_prune_ts = now
            await self.db.liqmap_prune_snapshots(now - self.retention_days * 86_400.0)
        return fired

    async def _mark_open(self, market_state, now: float) -> None:
        still: list[_OpenEvent] = []
        for oe in self._open:
            px = market_state.mid(oe.symbol) or market_state.last_price(oe.symbol)
            if not px or oe.px0 <= 0:
                still.append(oe)
                continue
            r = oe.direction * (px / oe.px0 - 1.0) * 10_000.0
            oe.mfe = max(oe.mfe, r)
            oe.mae = min(oe.mae, r)
            upd: dict = {}
            for h in HORIZONS_S:
                if h in oe.filled or now < oe.ts + h:
                    continue
                oe.filled.add(h)
                # a late tick must not masquerade as the horizon price;
                # the study refills such gaps from the snapshot table
                if now <= oe.ts + h + max(15.0, 0.05 * h):
                    upd[f"r{h}"] = round(r, 2)
            done = len(oe.filled) == len(HORIZONS_S)
            if upd or done:
                upd.update(mfe_bps=round(oe.mfe, 2), mae_bps=round(oe.mae, 2), done=int(done))
                await self.db.liqmap_update_event(oe.event_id, **upd)
            if not done:
                still.append(oe)
        self._open = still

    def status(self) -> dict:
        return {"events_fired": self.n_events, "events_open": len(self._open)}


# Keys that are zero most of the time; readers treat a missing one as 0.
_SPARSE_PREFIXES = ("fuel_", "swept_", "conf_", "ffill_")


def _compact(row: dict) -> dict:
    """Snapshot row as stored: no nulls, USD rounded, sparse zeros dropped.
    Cuts a row from ~800 to ~350 bytes (8 symbols x 2880 rows/day add up)."""
    out = {}
    for k, v in row.items():
        if v is None or k in ("ts", "ledger_ts"):
            continue
        if not v and k.startswith(_SPARSE_PREFIXES):
            continue
        if isinstance(v, float):
            out[k] = round(v) if abs(v) >= 1000 else round(v, 6)
        else:
            out[k] = v
    return out
