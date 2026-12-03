from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Iterable


TIMEFRAME_SECONDS: dict[str, int] = {
    "1m":  60,
    "5m":  300,
    "15m": 900,
    "1h":  3600,
    "4h":  14_400,
    "1d":  86_400,
}

MAX_CANDLES = 2000


@dataclass
class Candle:
    ts:     int      # unix seconds, aligned to timeframe boundary
    open:   float
    high:   float
    low:    float
    close:  float
    volume: float
    vwap:   float = 0.0

    def merge_tick(self, price: float, volume: float):
        self.high   = max(self.high, price)
        self.low    = min(self.low,  price)
        self.close  = price
        new_vol     = self.volume + volume
        if new_vol > 0:
            self.vwap = (self.vwap * self.volume + price * volume) / new_vol
        self.volume = new_vol

    @classmethod
    def from_tick(cls, ts: int, price: float, volume: float) -> "Candle":
        return cls(ts=ts, open=price, high=price, low=price, close=price,
                   volume=volume, vwap=price)


def align_ts(ts: float, tf_seconds: int) -> int:
    return int(ts) - (int(ts) % tf_seconds)


class CandleBuffer:
    """Rolling buffer свечей одного таймфрейма одного символа."""

    def __init__(self, timeframe: str, maxlen: int = MAX_CANDLES):
        if timeframe not in TIMEFRAME_SECONDS:
            raise ValueError(f"unknown timeframe {timeframe}")
        self.timeframe = timeframe
        self.tf_seconds = TIMEFRAME_SECONDS[timeframe]
        self._deque: deque[Candle] = deque(maxlen=maxlen)

    def __len__(self) -> int:
        return len(self._deque)

    def __iter__(self):
        return iter(self._deque)

    def __getitem__(self, idx):
        if isinstance(idx, slice):
            return list(self._deque)[idx]
        return list(self._deque)[idx]

    def last(self) -> Candle | None:
        return self._deque[-1] if self._deque else None

    def tail(self, n: int) -> list[Candle]:
        if n <= 0:
            return []
        if n >= len(self._deque):
            return list(self._deque)
        return list(self._deque)[-n:]

    def add_tick(self, ts: float, price: float, volume: float):
        """Добавить trade tick. Обновляет текущую свечу или открывает новую."""
        bucket = align_ts(ts, self.tf_seconds)
        last = self.last()
        if last is None or bucket > last.ts:
            # fill gaps с flat-свечами если есть пропуски
            if last is not None:
                expected = last.ts + self.tf_seconds
                while expected < bucket:
                    self._deque.append(Candle(
                        ts=expected, open=last.close, high=last.close,
                        low=last.close, close=last.close, volume=0.0,
                        vwap=last.close,
                    ))
                    expected += self.tf_seconds
            self._deque.append(Candle.from_tick(bucket, price, volume))
        else:
            last.merge_tick(price, volume)

    def ingest_candles(self, candles: Iterable[Candle]):
        """Массовая загрузка готовых свечей (REST backfill).
        Идёт в хронологическом порядке, перезаписывает дубликаты по ts."""
        sorted_candles = sorted(candles, key=lambda c: c.ts)
        for c in sorted_candles:
            if not self._deque:
                self._deque.append(c)
                continue
            last = self._deque[-1]
            if c.ts > last.ts:
                self._deque.append(c)
            elif c.ts == last.ts:
                self._deque[-1] = c  # overwrite with fresher data


class CandleStore:
    """Хранилище свечей всех символов всех таймфреймов."""

    def __init__(self, symbols: list[str], timeframes: list[str] | None = None):
        self.timeframes = timeframes or list(TIMEFRAME_SECONDS.keys())
        self._buffers: dict[str, dict[str, CandleBuffer]] = {
            sym: {tf: CandleBuffer(tf) for tf in self.timeframes}
            for sym in symbols
        }

    def buffer(self, symbol: str, timeframe: str) -> CandleBuffer:
        try:
            return self._buffers[symbol][timeframe]
        except KeyError:
            raise KeyError(f"no buffer for {symbol} {timeframe}") from None

    def candles(self, symbol: str, timeframe: str, n: int | None = None) -> list[Candle]:
        buf = self.buffer(symbol, timeframe)
        return buf.tail(n) if n is not None else list(buf)

    def last(self, symbol: str, timeframe: str) -> Candle | None:
        return self.buffer(symbol, timeframe).last()

    def last_price(self, symbol: str) -> float | None:
        for tf in ("1m", "5m", "15m", "1h"):
            if tf not in self.timeframes:
                continue
            c = self.last(symbol, tf)
            if c:
                return c.close
        return None

    def add_tick(self, symbol: str, ts: float, price: float, volume: float):
        """Распределяет tick по всем таймфреймам символа."""
        for tf in self.timeframes:
            self._buffers[symbol][tf].add_tick(ts, price, volume)

    def ingest_rest_candles(self, symbol: str, timeframe: str, candles: Iterable[Candle]):
        self._buffers[symbol][timeframe].ingest_candles(candles)
