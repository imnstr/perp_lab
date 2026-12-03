"""Tick-level WS коллектор для ML training set.

Пишет три типа parquet:
  trades_{SYM}_{YYYYMMDD}_{PART}.parquet    — трейды
  book_{SYM}_{YYYYMMDD}_{PART}.parquet      — L1+L5+L20 book snapshots
  ctx_{SYM}_{YYYYMMDD}_{PART}.parquet       — funding / OI / oraclePx / markPx

Fixes из Fable-аудита:
- close() обнуляет _writer_day → reconnect не труницует файл
- rotation каждые ROTATION_MIN минут → ограничение WS-reconnect потерь
- L1 best_bid_size / best_ask_size → основа OFI
- подписка на activeAssetCtx → derivatives features
- подписка на bbo → L1 updates (на некоторых символах чаще чем l2Book)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import websockets


HL_WS = "wss://api.hyperliquid.xyz/ws"
OUT_DIR = Path(__file__).parent / "ticks"
OUT_DIR.mkdir(parents=True, exist_ok=True)

FLUSH_EVERY_N  = 500
FLUSH_EVERY_S  = 30
ROTATION_MIN   = 5      # новый part-файл каждые N минут. Fable fix: lost-footer при crash
                        # ограничен этим окном; маленький value → первый part быстрее становится
                        # readable.


class ParquetBuffer:
    """Append-only parquet writer. Auto-rotates parts.
    Fixed: close() clears _writer_day so reconnect opens fresh part."""
    def __init__(self, prefix: str, columns: list[str]):
        self.prefix = prefix
        self.columns = columns
        self.rows: list[dict] = []
        self.last_flush = time.time()
        self._writer: pq.ParquetWriter | None = None
        self._writer_day: str | None = None
        self._writer_opened_ts: float = 0.0
        self._writer_path: Path | None = None
        self._part = 0

    def append(self, row: dict):
        self.rows.append(row)

    def should_flush(self) -> bool:
        return (
            len(self.rows) >= FLUSH_EVERY_N
            or (self.rows and time.time() - self.last_flush > FLUSH_EVERY_S)
        )

    def _should_rotate(self, day: str) -> bool:
        if self._writer_day != day:
            return True
        if self._writer_opened_ts and (time.time() - self._writer_opened_ts) > ROTATION_MIN * 60:
            return True
        return False

    def _open_writer(self, day: str, schema: pa.Schema):
        if self._writer is not None:
            self._writer.close()
        # ищем следующий part-номер для day
        if self._writer_day != day:
            self._part = 0
        while True:
            candidate = OUT_DIR / f"{self.prefix}_{day}_{self._part:04d}.parquet"
            if not candidate.exists():
                self._writer_path = candidate
                break
            self._part += 1
        self._writer = pq.ParquetWriter(str(self._writer_path), schema, compression="snappy")
        self._writer_day = day
        self._writer_opened_ts = time.time()

    def flush(self):
        if not self.rows:
            return
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        df = pd.DataFrame(self.rows, columns=self.columns)
        table = pa.Table.from_pandas(df, preserve_index=False)
        if self._should_rotate(day):
            self._open_writer(day, table.schema)
            self._part += 1
        if self._writer is None:
            self._open_writer(day, table.schema)
        self._writer.write_table(table)
        n = len(self.rows)
        self.rows.clear()
        self.last_flush = time.time()
        print(f"[FLUSH] {self._writer_path.name}  +{n} rows")

    def close(self):
        """Закрывает текущий writer и обнуляет day/path — при следующем flush
        будет открыт НОВЫЙ part-файл, старый не будет truncate'нут."""
        if self._writer is not None:
            self._writer.close()
        self._writer = None
        self._writer_day = None     # ← critical fix
        self._writer_path = None
        self._writer_opened_ts = 0.0


async def collect_symbol(symbol: str):
    trade_cols = ["ts", "tid", "price", "size", "side"]
    book_cols  = ["ts",
                  "best_bid", "best_ask", "mid", "spread_bps",
                  "best_bid_size", "best_ask_size",
                  "bid_vol_5", "ask_vol_5", "bid_vol_20", "ask_vol_20",
                  "imb_5", "imb_20"]
    ctx_cols   = ["ts", "mark_px", "oracle_px", "funding", "open_interest", "premium"]
    bbo_cols   = ["ts", "bid_px", "bid_sz", "ask_px", "ask_sz"]  # A4 (Fable): L1 updates

    trade_buf = ParquetBuffer(f"trades_{symbol}", trade_cols)
    book_buf  = ParquetBuffer(f"book_{symbol}",   book_cols)
    ctx_buf   = ParquetBuffer(f"ctx_{symbol}",    ctx_cols)
    bbo_buf   = ParquetBuffer(f"bbo_{symbol}",    bbo_cols)
    _ALL_BUFFERS.extend([trade_buf, book_buf, ctx_buf, bbo_buf])

    async def flusher():
        while True:
            await asyncio.sleep(5)
            for b in (trade_buf, book_buf, ctx_buf, bbo_buf):
                if b.should_flush():
                    b.flush()

    flush_task = asyncio.create_task(flusher())

    while True:
        try:
            async with websockets.connect(HL_WS, ping_interval=20, ping_timeout=10) as ws:
                await ws.send(json.dumps({
                    "method": "subscribe",
                    "subscription": {"type": "trades", "coin": symbol},
                }))
                await ws.send(json.dumps({
                    "method": "subscribe",
                    "subscription": {"type": "l2Book", "coin": symbol},
                }))
                await ws.send(json.dumps({
                    "method": "subscribe",
                    "subscription": {"type": "activeAssetCtx", "coin": symbol},
                }))
                # A4 (Fable): bbo channel — L1 updates на каждое изменение best bid/ask
                await ws.send(json.dumps({
                    "method": "subscribe",
                    "subscription": {"type": "bbo", "coin": symbol},
                }))
                print(f"[{symbol}] subscribed trades + l2Book + activeAssetCtx + bbo")

                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    ch = msg.get("channel")
                    data = msg.get("data")

                    if ch == "trades" and isinstance(data, list):
                        for t in data:
                            if not isinstance(t, dict): continue
                            try:
                                trade_buf.append({
                                    "ts":    (int(t.get("time", 0)) or int(time.time()*1000)) / 1000,
                                    "tid":   t.get("tid", 0),
                                    "price": float(t["px"]),
                                    "size":  float(t["sz"]),
                                    "side":  "buy" if t.get("side") == "B" else "sell",
                                })
                            except (KeyError, ValueError, TypeError):
                                continue

                    elif ch == "l2Book" and isinstance(data, dict):
                        levels = data.get("levels")
                        if not isinstance(levels, list) or len(levels) != 2: continue
                        try:
                            bids = [(float(r["px"]), float(r["sz"])) for r in levels[0]]
                            asks = [(float(r["px"]), float(r["sz"])) for r in levels[1]]
                            if not bids or not asks: continue
                            best_bid, bbs = bids[0]
                            best_ask, bas = asks[0]
                            mid = (best_bid + best_ask) / 2
                            spread_bps = (best_ask - best_bid) / best_bid * 10_000
                            bv5  = sum(s for _, s in bids[:5]);  av5  = sum(s for _, s in asks[:5])
                            bv20 = sum(s for _, s in bids[:20]); av20 = sum(s for _, s in asks[:20])
                            imb5  = (bv5  - av5)  / (bv5  + av5)  if (bv5+av5)  > 0 else 0
                            imb20 = (bv20 - av20) / (bv20 + av20) if (bv20+av20) > 0 else 0
                            book_buf.append({
                                "ts": (int(data.get("time", 0)) or int(time.time()*1000)) / 1000,
                                "best_bid": best_bid, "best_ask": best_ask,
                                "mid": mid, "spread_bps": spread_bps,
                                "best_bid_size": bbs, "best_ask_size": bas,
                                "bid_vol_5": bv5, "ask_vol_5": av5,
                                "bid_vol_20": bv20, "ask_vol_20": av20,
                                "imb_5": imb5, "imb_20": imb20,
                            })
                        except (KeyError, ValueError, TypeError):
                            continue

                    elif ch == "activeAssetCtx" and isinstance(data, dict):
                        try:
                            ctx = data.get("ctx") or data
                            mark = float(ctx.get("markPx", 0)) if ctx.get("markPx") else None
                            oracle = float(ctx.get("oraclePx", 0)) if ctx.get("oraclePx") else None
                            funding = float(ctx.get("funding", 0)) if ctx.get("funding") else 0.0
                            oi = float(ctx.get("openInterest", 0)) if ctx.get("openInterest") else 0.0
                            premium = ((mark - oracle) / oracle) if (mark and oracle) else None
                            ctx_buf.append({
                                "ts":            time.time(),
                                "mark_px":       mark,
                                "oracle_px":     oracle,
                                "funding":       funding,
                                "open_interest": oi,
                                "premium":       premium,
                            })
                        except (KeyError, ValueError, TypeError):
                            continue

                    # A4 (Fable): bbo — L1 price/size updates на каждое изменение
                    # Format: {"channel":"bbo","data":{"coin":"BTC","time":T,"bbo":[{"px":...,"sz":...,"n":...},{"px":...,"sz":...,"n":...}]}}
                    elif ch == "bbo" and isinstance(data, dict):
                        bbo = data.get("bbo")
                        if not isinstance(bbo, list) or len(bbo) != 2:
                            continue
                        try:
                            bid, ask = bbo[0], bbo[1]
                            if not bid or not ask:
                                continue
                            bbo_buf.append({
                                "ts":    (int(data.get("time", 0)) or int(time.time()*1000)) / 1000,
                                "bid_px": float(bid["px"]),
                                "bid_sz": float(bid["sz"]),
                                "ask_px": float(ask["px"]),
                                "ask_sz": float(ask["sz"]),
                            })
                        except (KeyError, ValueError, TypeError):
                            continue

        except Exception as e:
            print(f"[{symbol}] WS crashed: {e}; reconnect in 3s")
            for b in (trade_buf, book_buf, ctx_buf, bbo_buf):
                b.flush(); b.close()
            await asyncio.sleep(3)


_ALL_BUFFERS: list[ParquetBuffer] = []


def _flush_and_close_all():
    for b in _ALL_BUFFERS:
        try:
            b.flush()
            b.close()
        except Exception as e:
            print(f"[SHUTDOWN] flush/close error: {e}")


async def main():
    import signal
    p = argparse.ArgumentParser()
    p.add_argument("--symbols", default="BTC,ETH,SOL,HYPE,DOGE,AVAX,LINK,SUI")
    args = p.parse_args()
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    print(f"[COLLECT] starting on {symbols}  → {OUT_DIR}  rotation={ROTATION_MIN}min")

    # Graceful shutdown: SIGTERM/SIGINT → flush + close всех writer'ов
    # чтобы parquet footer записался и файл стал readable.
    loop = asyncio.get_running_loop()
    stop_evt = asyncio.Event()
    def _handle(sig):
        print(f"[COLLECT] signal {sig} → graceful shutdown")
        _flush_and_close_all()
        stop_evt.set()
    try:
        loop.add_signal_handler(signal.SIGTERM, _handle, "SIGTERM")
        loop.add_signal_handler(signal.SIGINT,  _handle, "SIGINT")
    except NotImplementedError:
        pass  # Windows не поддерживает add_signal_handler

    tasks = [asyncio.create_task(collect_symbol(s)) for s in symbols]
    done, pending = await asyncio.wait(tasks + [asyncio.create_task(stop_evt.wait())],
                                       return_when=asyncio.FIRST_COMPLETED)
    for t in pending: t.cancel()
    _flush_and_close_all()


if __name__ == "__main__":
    asyncio.run(main())
