from __future__ import annotations

import json
import time
from pathlib import Path

import aiosqlite


SCHEMA = Path(__file__).with_name("schema.sql").read_text()


class Database:
    def __init__(self, path: str, wal: bool = True):
        self.path = path
        self.wal  = wal
        self._conn: aiosqlite.Connection | None = None

    async def connect(self):
        self._conn = await aiosqlite.connect(self.path)
        if self.wal:
            await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()

    async def close(self):
        if self._conn:
            await self._conn.close()

    async def log_trade(self, **kw):
        kw.setdefault("ts", int(time.time()))
        cols = ",".join(kw.keys())
        ph   = ",".join("?" * len(kw))
        await self._conn.execute(f"INSERT INTO trades ({cols}) VALUES ({ph})", tuple(kw.values()))
        await self._conn.commit()

    async def log_signal(self, symbol: str, name: str, value: float, meta: dict):
        await self._conn.execute(
            "INSERT INTO signals_history (ts, symbol, signal, value, meta) VALUES (?,?,?,?,?)",
            (int(time.time()), symbol, name, value, json.dumps(meta or {})),
        )
        await self._conn.commit()

    async def snapshot(self, equity, realized, unrealized, open_pos, dd_pct):
        await self._conn.execute(
            "INSERT OR REPLACE INTO state_snapshots (ts, equity_usd, realized_usd, unrealized_usd, open_positions, drawdown_pct) VALUES (?,?,?,?,?,?)",
            (int(time.time()), equity, realized, unrealized, open_pos, dd_pct),
        )
        await self._conn.commit()

    async def log_config_patch(self, patch: dict, applied_by: str | None = None):
        await self._conn.execute(
            "INSERT INTO config_history (ts, patch_json, applied_by) VALUES (?,?,?)",
            (int(time.time()), json.dumps(patch), applied_by),
        )
        await self._conn.commit()

    async def save_position(self, pos):
        await self._conn.execute(
            "INSERT OR REPLACE INTO positions "
            "(symbol, side, entry_price, size_contracts, notional_usd, stop_price, take_price, opened_ts, open_fees_usd, peak_price) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (pos.symbol, pos.side, pos.entry_price, pos.size_contracts,
             pos.notional_usd, pos.stop_price, pos.take_price, int(pos.opened_ts),
             getattr(pos, "open_fees_usd", 0.0), getattr(pos, "peak_price", None)),
        )
        await self._conn.commit()

    async def delete_position(self, symbol: str):
        await self._conn.execute("DELETE FROM positions WHERE symbol = ?", (symbol,))
        await self._conn.commit()

    async def load_positions(self) -> list[dict]:
        async with self._conn.execute("SELECT * FROM positions") as cur:
            rows = await cur.fetchall()
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in rows]

    # ─── liq_map shadow book ─────────────────────────────────────────────

    _LIQMAP_EVENT_COLS = frozenset(
        {"r60", "r300", "r900", "r1800", "r3600", "mfe_bps", "mae_bps", "done"})

    async def liqmap_insert_event(self, ts: float, symbol: str, kind: str, direction: int,
                                  strength: float, px0: float, row: dict) -> int:
        cur = await self._conn.execute(
            "INSERT INTO liqmap_events (ts, symbol, kind, direction, strength, px0, row) "
            "VALUES (?,?,?,?,?,?,?)",
            (ts, symbol, kind, direction, strength, px0, json.dumps(row, separators=(",", ":"))),
        )
        await self._conn.commit()
        return cur.lastrowid

    async def liqmap_update_event(self, event_id: int, **cols):
        cols = {k: v for k, v in cols.items() if k in self._LIQMAP_EVENT_COLS}
        if not cols:
            return
        sets = ",".join(f"{k}=?" for k in cols)
        await self._conn.execute(
            f"UPDATE liqmap_events SET {sets} WHERE id=?", (*cols.values(), event_id))
        await self._conn.commit()

    async def liqmap_insert_snapshots(self, rows: list[tuple]):
        """rows: (ts, symbol, mark, mid, row_json)."""
        if not rows:
            return
        await self._conn.executemany(
            "INSERT OR REPLACE INTO liqmap_snapshots (ts, symbol, mark, mid, row) "
            "VALUES (?,?,?,?,?)", rows)
        await self._conn.commit()

    async def liqmap_prune_snapshots(self, before_ts: float):
        await self._conn.execute("DELETE FROM liqmap_snapshots WHERE ts < ?", (int(before_ts),))
        await self._conn.commit()

    async def liqmap_recent_events(self, limit: int = 50) -> list[dict]:
        async with self._conn.execute(
            "SELECT id, ts, symbol, kind, direction, strength, px0, r60, r300, r900, r1800, "
            "r3600, mfe_bps, mae_bps, done FROM liqmap_events ORDER BY id DESC LIMIT ?",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in rows]

    # ─── trend paper book ────────────────────────────────────────────────

    async def trend_record_trades(self, trades: list[dict]):
        if not trades:
            return
        await self._conn.executemany(
            "INSERT INTO trend_trades (ts, coin, side, units, px, notional, fee, reason) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [(t["ts"], t["coin"], t["side"], t["units"], t["px"], t["notional"], t["fee"],
              t.get("reason")) for t in trades])
        await self._conn.commit()

    async def trend_snapshot(self, ts: int, equity: float, gross: float, net: float,
                             realized: float, unrealized: float, fees: float, funding: float):
        await self._conn.execute(
            "INSERT OR REPLACE INTO trend_equity "
            "(ts, equity, gross, net, realized, unrealized, fees, funding) VALUES (?,?,?,?,?,?,?,?)",
            (ts, equity, gross, net, realized, unrealized, fees, funding))
        await self._conn.commit()

    async def trend_save_state(self, state_json: str, positions: list[tuple]):
        """Account totals and the full position list, replaced in one transaction."""
        await self._conn.execute(
            "INSERT OR REPLACE INTO trend_state (k, v) VALUES ('book', ?)", (state_json,))
        await self._conn.execute("DELETE FROM trend_positions")
        if positions:
            await self._conn.executemany(
                "INSERT INTO trend_positions (coin, units, avg_px) VALUES (?,?,?)", positions)
        await self._conn.commit()

    async def trend_load_state(self) -> tuple[str | None, list[tuple]]:
        async with self._conn.execute("SELECT v FROM trend_state WHERE k='book'") as cur:
            row = await cur.fetchone()
        async with self._conn.execute("SELECT coin, units, avg_px FROM trend_positions") as cur:
            rows = await cur.fetchall()
        return (row[0] if row else None), [tuple(r) for r in rows]

    async def trend_equity_curve(self, limit: int = 2000) -> list[dict]:
        async with self._conn.execute(
            "SELECT ts, equity, gross, net, fees, funding FROM trend_equity "
            "ORDER BY ts DESC LIMIT ?", (limit,)) as cur:
            rows = await cur.fetchall()
        return [{"ts": r[0], "equity": r[1], "gross": r[2], "net": r[3], "fees": r[4],
                 "funding": r[5]} for r in reversed(rows)]

    async def trend_recent_trades(self, limit: int = 50) -> list[dict]:
        async with self._conn.execute(
            "SELECT ts, coin, side, units, px, notional, fee, reason FROM trend_trades "
            "ORDER BY id DESC LIMIT ?", (limit,)) as cur:
            rows = await cur.fetchall()
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in rows]

    async def recent_trades(self, limit: int = 50) -> list[dict]:
        async with self._conn.execute(
            "SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in rows]

    async def equity_curve(self, limit: int = 1000) -> list[dict]:
        async with self._conn.execute(
            "SELECT ts, equity_usd, drawdown_pct FROM state_snapshots ORDER BY ts DESC LIMIT ?",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
            return [{"ts": r[0], "equity": r[1], "dd": r[2]} for r in reversed(rows)]
