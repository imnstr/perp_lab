from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from .candles import TIMEFRAME_SECONDS, align_ts, MAX_CANDLES


@dataclass
class CvdBucket:
    ts:     int         # aligned timeframe boundary
    delta:  float       # сумма (buy_vol - sell_vol) внутри бакета
    cvd:    float       # cumulative от самого начала


class CvdCalculator:
    """Агрегатор CVD одного таймфрейма одного символа.
    Хранит ряд cumulative значений, выровненный с границами свечей."""

    def __init__(self, timeframe: str, maxlen: int = MAX_CANDLES):
        if timeframe not in TIMEFRAME_SECONDS:
            raise ValueError(f"unknown timeframe {timeframe}")
        self.timeframe  = timeframe
        self.tf_seconds = TIMEFRAME_SECONDS[timeframe]
        self._deque: deque[CvdBucket] = deque(maxlen=maxlen)
        self._cumulative: float = 0.0

    def __len__(self) -> int:
        return len(self._deque)

    def add_trade(self, ts: float, price: float, size: float, side: str):
        """side: 'buy' = aggressor on bid-side (market buy), 'sell' = market sell."""
        bucket = align_ts(ts, self.tf_seconds)
        delta  = size if side == "buy" else -size
        self._cumulative += delta

        last = self._deque[-1] if self._deque else None
        if last is None or bucket > last.ts:
            if last is not None:
                expected = last.ts + self.tf_seconds
                while expected < bucket:
                    # flat бакет без трейдов, cvd не меняется
                    self._deque.append(CvdBucket(expected, 0.0, last.cvd))
                    expected += self.tf_seconds
            self._deque.append(CvdBucket(bucket, delta, self._cumulative))
        else:
            last.delta += delta
            last.cvd    = self._cumulative

    def series_cvd(self, n: int | None = None) -> list[float]:
        if n is None or n >= len(self._deque):
            return [b.cvd for b in self._deque]
        return [b.cvd for b in list(self._deque)[-n:]]

    def series_delta(self, n: int | None = None) -> list[float]:
        if n is None or n >= len(self._deque):
            return [b.delta for b in self._deque]
        return [b.delta for b in list(self._deque)[-n:]]

    def last(self) -> CvdBucket | None:
        return self._deque[-1] if self._deque else None

    def ema(self, period: int) -> list[float]:
        """EMA сглаживание cumulative CVD."""
        if not self._deque:
            return []
        alpha = 2 / (period + 1)
        out: list[float] = []
        acc: float | None = None
        for b in self._deque:
            acc = b.cvd if acc is None else alpha * b.cvd + (1 - alpha) * acc
            out.append(acc)
        return out


class CvdStore:
    """CVD по всем символам всем таймфреймам."""

    def __init__(self, symbols: list[str], timeframes: list[str] | None = None):
        self.timeframes = timeframes or list(TIMEFRAME_SECONDS.keys())
        self._calcs: dict[str, dict[str, CvdCalculator]] = {
            s: {tf: CvdCalculator(tf) for tf in self.timeframes}
            for s in symbols
        }

    def calc(self, symbol: str, timeframe: str) -> CvdCalculator:
        return self._calcs[symbol][timeframe]

    def add_trade(self, symbol: str, ts: float, price: float, size: float, side: str):
        for tf in self.timeframes:
            self._calcs[symbol][tf].add_trade(ts, price, size, side)

    def series(self, symbol: str, timeframe: str, n: int | None = None) -> list[float]:
        return self._calcs[symbol][timeframe].series_cvd(n)

    def last(self, symbol: str, timeframe: str) -> CvdBucket | None:
        return self._calcs[symbol][timeframe].last()
