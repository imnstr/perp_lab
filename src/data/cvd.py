from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from .candles import TIMEFRAME_SECONDS, align_ts, MAX_CANDLES


@dataclass
class CvdBucket:
    ts:     int         # aligned timeframe boundary
    delta:  float       # сумма (buy_vol - sell_vol) внутри бакета
    cvd:    float       # cumulative от самого начала
    is_warmup: bool = False   # A9 (Fable): True если bucket из candle-colored warmup —
                              # при первом live-трейде в этот bucket он сбрасывается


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

    def add_trade(self, ts: float, price: float, size: float, side: str,
                  is_warmup: bool = False):
        """side: 'buy' = aggressor on bid-side (market buy), 'sell' = market sell.
        is_warmup: True если это candle-colored volume из warmup — bucket помечается.
        Когда приходит live-трейд в bucket с is_warmup=True — bucket сбрасывается
        (откат cumulative) и пересчитывается с нуля с живыми данными."""
        bucket = align_ts(ts, self.tf_seconds)
        delta  = size if side == "buy" else -size

        last = self._deque[-1] if self._deque else None

        # A9: если LIVE трейд попадает в warmup bucket — откатываем его contribution
        if not is_warmup and last is not None and last.ts == bucket and last.is_warmup:
            # откатываем warmup вклад
            self._cumulative -= last.delta
            last.delta = 0.0
            last.cvd   = self._cumulative
            last.is_warmup = False

        self._cumulative += delta

        if last is None or bucket > last.ts:
            if last is not None:
                expected = last.ts + self.tf_seconds
                while expected < bucket:
                    # flat бакет без трейдов
                    self._deque.append(CvdBucket(expected, 0.0, last.cvd, is_warmup=last.is_warmup))
                    expected += self.tf_seconds
            self._deque.append(CvdBucket(bucket, delta, self._cumulative, is_warmup=is_warmup))
        else:
            last.delta += delta
            last.cvd    = self._cumulative
            # если текущий трейд live — bucket теряет warmup-flag
            if not is_warmup:
                last.is_warmup = False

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

    def add_trade(self, symbol: str, ts: float, price: float, size: float, side: str,
                  is_warmup: bool = False):
        for tf in self.timeframes:
            self._calcs[symbol][tf].add_trade(ts, price, size, side, is_warmup=is_warmup)

    def series(self, symbol: str, timeframe: str, n: int | None = None) -> list[float]:
        return self._calcs[symbol][timeframe].series_cvd(n)

    def last(self, symbol: str, timeframe: str) -> CvdBucket | None:
        return self._calcs[symbol][timeframe].last()
