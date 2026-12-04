"""Прогрев market_state исторической REST-историей перед live loop.
Без прогрева индикаторы (regime, trend, CVD) требуют дней работы чтобы
начать давать осмысленные значения."""
from __future__ import annotations

import time
import httpx

from .candles import Candle, TIMEFRAME_SECONDS, MAX_CANDLES


HL_INFO_URL = "https://api.hyperliquid.xyz/info"
CHUNK_LIMIT = 5000


async def _fetch_candles(
    client: httpx.AsyncClient, symbol: str, interval: str,
    start_ms: int, end_ms: int,
) -> list[Candle]:
    r = await client.post(HL_INFO_URL, json={
        "type": "candleSnapshot",
        "req":  {"coin": symbol, "interval": interval,
                 "startTime": start_ms, "endTime": end_ms},
    })
    r.raise_for_status()
    rows = r.json() or []
    out: list[Candle] = []
    for rw in rows:
        try:
            out.append(Candle(
                ts=int(rw["t"]) // 1000,  # ms→s
                open=float(rw["o"]), high=float(rw["h"]),
                low=float(rw["l"]),  close=float(rw["c"]),
                volume=float(rw["v"]),
            ))
        except (KeyError, ValueError, TypeError):
            continue
    return out


async def warmup_symbol(
    market_state, symbol: str,
    timeframes: list[str] = ("1m", "5m", "15m", "1h", "4h"),
    lookback_days: int = 14,
):
    """Скачивает последние lookback_days истории свечей на каждый
    timeframe и ingest'ит в market_state. Вызывается при старте live loop."""
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - lookback_days * 86400_000
    async with httpx.AsyncClient(timeout=30) as client:
        for tf in timeframes:
            tf_ms = TIMEFRAME_SECONDS[tf] * 1000
            # Never ask further back than the buffer holds. The venue keeps only
            # its ~5000 newest candles per interval: a 1m request that starts
            # 14 days back returns nothing, the loop below stops on the first
            # empty chunk, and every boot began with zero 1m candles.
            cursor = max(start_ms, now_ms - MAX_CANDLES * tf_ms)
            total = 0
            while cursor < now_ms:
                chunk_end = min(cursor + CHUNK_LIMIT * tf_ms, now_ms)
                try:
                    candles = await _fetch_candles(client, symbol, tf, cursor, chunk_end)
                except httpx.HTTPError as e:
                    print(f"[WARMUP] {symbol} {tf} chunk err: {e}")
                    break
                if not candles:
                    break
                market_state.candles_store.ingest_rest_candles(symbol, tf, candles)
                total += len(candles)
                cursor = chunk_end + 1
            print(f"[WARMUP] {symbol} {tf}: {total} candles")

    # приблизить last_price к текущему
    for tf in ("1m", "5m", "15m"):
        last = market_state.candles_store.last(symbol, tf)
        if last:
            break


async def warmup_all(market_state, symbols: list[str], lookback_days: int = 14):
    for sym in symbols:
        try:
            await warmup_symbol(market_state, sym, lookback_days=lookback_days)
        except Exception as e:
            print(f"[WARMUP] {sym} failed: {e}")


def warmup_cvd_from_candles(market_state, symbols: list[str]):
    """Строит CVD из уже загруженных свечей (candle-classified approximation):
      close > open → delta = +volume (bullish candle, aggressor-buy dominated)
      close < open → delta = -volume
      close == open → delta = 0
    Применяется к 1m/5m/15m/1h/4h независимо — каждый tf получает свою CVD историю.
    Это грубая аппроксимация, но даёт CvdDivergence реальные данные до того как
    live trade feed накопит точный tick-level CVD."""
    for sym in symbols:
        for tf in ("5m", "15m", "1h"):
            candles = market_state.candles_store.candles(sym, tf)
            if not candles:
                continue
            calc = market_state.cvd_store.calc(sym, tf)
            for c in candles:
                if c.volume <= 0:
                    continue
                if c.close > c.open:
                    side = "buy"
                elif c.close < c.open:
                    side = "sell"
                else:
                    continue
                # передаём середину свечи как ts чтобы попасть в её bucket
                calc.add_trade(c.ts + 1, c.close, c.volume, side, is_warmup=True)
            print(f"[WARMUP] CVD {sym} {tf}: {len(calc)} buckets")


async def fetch_initial_funding(market_state, symbols: list[str], points: int = 25):
    """Hyperliquid funding history — ограничено, берём что есть."""
    async with httpx.AsyncClient(timeout=15) as client:
        for sym in symbols:
            try:
                r = await client.post(HL_INFO_URL, json={
                    "type": "fundingHistory",
                    "coin": sym,
                    "startTime": int((time.time() - 30 * 86400) * 1000),
                })
                if r.status_code != 200:
                    continue
                data = r.json() or []
                for entry in data[-points:]:
                    rate = float(entry.get("fundingRate", 0))
                    ts   = int(entry.get("time", 0)) // 1000
                    market_state.ingest_funding(sym, rate, ts)
                print(f"[WARMUP] {sym} funding: {min(len(data), points)} points")
            except Exception as e:
                print(f"[WARMUP] funding {sym} failed: {e}")
