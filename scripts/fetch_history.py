"""Скачивание исторических свечей с Hyperliquid REST для backtest.

Hyperliquid API: candleSnapshot возвращает до 5000 свечей за запрос.
Этот скрипт разбивает период на чанки, фетчит, мерджит с существующим
parquet-файлом (идемпотентно — повторный запуск даст тот же результат).

Schema parquet файла (нижний регистр):
    t  int64   unix ms (timestamp)
    o  float64 open
    h  float64 high
    l  float64 low
    c  float64 close
    v  float64 volume

Usage:
    python -m scripts.fetch_history --from 2026-06-01 --to 2026-11-30 \\
        --symbols BTC,ETH,SOL --timeframe 1m
"""
from __future__ import annotations

import argparse
import asyncio
import time
from pathlib import Path

import httpx
import pandas as pd


OUT_DIR = Path("data/history")
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
CHUNK_LIMIT = 5000  # лимит Hyperliquid API

TIMEFRAME_MS = {
    "1m":  60_000,
    "5m":  300_000,
    "15m": 900_000,
    "1h":  3_600_000,
    "4h":  14_400_000,
    "1d":  86_400_000,
}


async def _fetch_chunk(
    client: httpx.AsyncClient, symbol: str, interval: str,
    start_ms: int, end_ms: int,
) -> list[dict]:
    r = await client.post(HL_INFO_URL, json={
        "type": "candleSnapshot",
        "req":  {
            "coin":      symbol,
            "interval":  interval,
            "startTime": start_ms,
            "endTime":   end_ms,
        },
    })
    r.raise_for_status()
    return r.json() or []


def _normalize(rows: list[dict]) -> pd.DataFrame:
    """Hyperliquid candle rows: {t, T, s, i, o, h, l, c, v, n}
    где t = open time (ms), T = close time, o/h/l/c/v float-as-str, s=coin."""
    if not rows:
        return pd.DataFrame(columns=["t", "o", "h", "l", "c", "v"])
    recs = []
    for r in rows:
        try:
            recs.append({
                "t": int(r["t"]),
                "o": float(r["o"]),
                "h": float(r["h"]),
                "l": float(r["l"]),
                "c": float(r["c"]),
                "v": float(r["v"]),
            })
        except (KeyError, ValueError, TypeError):
            continue
    df = pd.DataFrame(recs).sort_values("t").reset_index(drop=True)
    df = df.drop_duplicates(subset=["t"], keep="last")
    return df


def _merge_with_existing(path: Path, new_df: pd.DataFrame) -> pd.DataFrame:
    if not path.exists():
        return new_df
    try:
        old = pd.read_parquet(path)
        old = old.rename(columns={c: c.lower() for c in old.columns})
        if "t" not in old.columns:
            # legacy — просто перезапишем
            return new_df
    except Exception:
        return new_df
    merged = pd.concat([old, new_df], ignore_index=True)
    merged = merged.sort_values("t").drop_duplicates(subset=["t"], keep="last").reset_index(drop=True)
    return merged


async def fetch_symbol(
    symbol: str, interval: str, start_ms: int, end_ms: int, out_dir: Path,
) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"hl_{symbol}_{interval}.parquet"
    tf_ms = TIMEFRAME_MS[interval]
    chunk_span_ms = CHUNK_LIMIT * tf_ms

    total_rows = 0
    async with httpx.AsyncClient(timeout=30) as client:
        cursor = start_ms
        while cursor < end_ms:
            chunk_end = min(cursor + chunk_span_ms, end_ms)
            try:
                rows = await _fetch_chunk(client, symbol, interval, cursor, chunk_end)
            except httpx.HTTPError as e:
                print(f"  [ERR] {symbol} chunk {cursor}..{chunk_end}: {e}; retry in 2s")
                await asyncio.sleep(2)
                continue
            new_df = _normalize(rows)
            total_rows += len(new_df)
            if not new_df.empty:
                merged = _merge_with_existing(path, new_df)
                merged.to_parquet(path, index=False)
            print(f"  [{symbol} {interval}] {cursor}..{chunk_end}  rows={len(new_df)}  file_total={_file_rows(path)}")
            cursor = chunk_end + 1
            await asyncio.sleep(0.2)  # rate limit polite delay
    return total_rows


def _file_rows(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        return len(pd.read_parquet(path))
    except Exception:
        return -1


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--from", dest="from_date", required=True, help="YYYY-MM-DD")
    p.add_argument("--to",   dest="to_date",   required=True, help="YYYY-MM-DD")
    p.add_argument("--symbols", required=True, help="comma-separated, e.g. BTC,ETH,SOL")
    p.add_argument("--timeframe", default="1m", choices=list(TIMEFRAME_MS.keys()))
    p.add_argument("--out", default=str(OUT_DIR))
    args = p.parse_args()

    start_ms = int(pd.Timestamp(args.from_date).timestamp() * 1000)
    end_ms   = int(pd.Timestamp(args.to_date).timestamp()   * 1000)
    if start_ms >= end_ms:
        raise SystemExit(f"from must be < to (got {args.from_date} .. {args.to_date})")

    out_dir = Path(args.out)
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]

    for sym in symbols:
        print(f"[FETCH] {sym} {args.timeframe} {args.from_date} → {args.to_date}")
        n = await fetch_symbol(sym, args.timeframe, start_ms, end_ms, out_dir)
        print(f"[FETCH] {sym}: {n} rows fetched this run")


if __name__ == "__main__":
    asyncio.run(main())
