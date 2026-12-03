from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from ..data.candles import Candle


HISTORY_DIR = Path("data/history")


@dataclass
class BarEvent:
    ts:     int
    symbol: str
    candle: Candle


def _load_parquet_candles(path: Path) -> list[Candle]:
    """Загружает parquet файл свечей. Схема: timestamp (ms), open, high, low, close, volume.
    Если pandas нет — fallback на простой CSV reader."""
    import pandas as pd
    df = pd.read_parquet(path)
    cols = {c.lower(): c for c in df.columns}
    ts_col  = cols.get("t") or cols.get("time") or cols.get("timestamp") or "t"
    out: list[Candle] = []
    for row in df.itertuples(index=False):
        d = row._asdict() if hasattr(row, "_asdict") else dict(zip(df.columns, row))
        ts_ms = int(d.get(ts_col, d.get("t", 0)))
        if ts_ms > 10 ** 12:
            ts_ms = ts_ms // 1000  # convert ms→s if needed
        out.append(Candle(
            ts=int(ts_ms),
            open=float(d.get(cols.get("o", "o"), d.get("open", 0))),
            high=float(d.get(cols.get("h", "h"), d.get("high", 0))),
            low=float(d.get(cols.get("l", "l"),  d.get("low",  0))),
            close=float(d.get(cols.get("c", "c"),d.get("close",0))),
            volume=float(d.get(cols.get("v", "v"),d.get("volume",0))),
        ))
    out.sort(key=lambda c: c.ts)
    return out


def load_history(symbol: str, timeframe: str = "1m",
                 history_dir: Path = HISTORY_DIR) -> list[Candle]:
    path = history_dir / f"hl_{symbol}_{timeframe}.parquet"
    if not path.exists():
        return []
    return _load_parquet_candles(path)


def merged_timeline(histories: dict[str, list[Candle]]) -> Iterator[BarEvent]:
    """Объединяет истории нескольких символов в один chronological stream.
    Используется k-way merge."""
    cursors = {sym: 0 for sym in histories}
    while True:
        next_sym = None
        next_ts  = None
        for sym, series in histories.items():
            if cursors[sym] >= len(series):
                continue
            ts = series[cursors[sym]].ts
            if next_ts is None or ts < next_ts:
                next_ts = ts
                next_sym = sym
        if next_sym is None:
            return
        candle = histories[next_sym][cursors[next_sym]]
        cursors[next_sym] += 1
        yield BarEvent(ts=next_ts, symbol=next_sym, candle=candle)


def feed_candle(market_state, symbol: str, candle: Candle):
    """Инжектит одну историческую свечу в market_state.
    CVD приближение по candle-classification: close>open → весь volume классифицирован
    как buy-aggressor, close<open → как sell. Это стандартная аппроксимация когда
    tick-level side недоступен (Fable fix: раньше было 50/50 → CVD тождественно ноль)."""
    if candle.volume > 0:
        if candle.close > candle.open:
            market_state.ingest_trade(symbol, candle.ts + 1, candle.close, candle.volume, "buy")
        elif candle.close < candle.open:
            market_state.ingest_trade(symbol, candle.ts + 1, candle.close, candle.volume, "sell")
        # close == open → не фидим (direction unknown)
    market_state.candles_store.buffer(symbol, "1m").ingest_candles([candle])
