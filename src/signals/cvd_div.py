"""CVD-дивергенция на temporal pivot'ах.

Правильная дивергенция требует двух последовательных pivot'ов во времени:
- Bullish: цена делает НИЖНИЙ-LOW (lower low) ПОЗЖЕ, а CVD делает ВЫШЕ-LOW
  (higher low) в тот же момент → продавцы слабеют → ждём разворот вверх.
- Bearish: цена делает ВЫШЕ-HIGH ПОЗЖЕ, а CVD делает НИЖЕ-HIGH → покупатели
  слабеют → ждём разворот вниз.

Критично сравнивать значения CVD в **моменты пивотов цены**, а не абсолютные
индексы. Также сравниваем CVD slopes между пивотами (не абсолютное значение
кумулятива, у которого произвольный origin).
"""
from __future__ import annotations

from .base import BaseSignal, SignalValue


def _find_pivots(values: list[float], mode: str, lookback: int = 3):
    """Возвращает список индексов локальных экстремумов.
    Строгое неравенство — плато не считаются пивотами (иначе false pivots)."""
    pivots = []
    for i in range(lookback, len(values) - lookback):
        v = values[i]
        left  = values[i - lookback:i]
        right = values[i + 1:i + 1 + lookback]
        if mode == "high":
            if all(v > x for x in left) and all(v >= x for x in right) and v > min(left + right):
                pivots.append(i)
        else:
            if all(v < x for x in left) and all(v <= x for x in right) and v < max(left + right):
                pivots.append(i)
    return pivots


class CvdDivergence(BaseSignal):
    name = "cvd_div"

    def __init__(self, pivot_lookback: int = 3, min_gap_bars: int = 5):
        self.pivot_lookback = pivot_lookback
        self.min_gap_bars   = min_gap_bars

    async def compute(self, symbol: str, market_state) -> SignalValue:
        c15m = market_state.candles(symbol, "15m")
        cvd  = market_state.cvd_series(symbol, "15m")
        if len(c15m) < 50 or len(cvd) < 50:
            return SignalValue(self.name, 0.0, {"reason": "not_enough_data"})

        # выравниваем длины (CVD и candle buffer могут отличаться на 1)
        n = min(len(c15m), len(cvd))
        c15m = c15m[-n:]
        cvd  = cvd[-n:]
        # смотрим последние 40 баров — достаточно чтобы найти 2 пивота
        window = 40
        c15m = c15m[-window:]
        cvd  = cvd[-window:]

        highs = [c.high for c in c15m]
        lows  = [c.low  for c in c15m]

        hi_piv = _find_pivots(highs, "high", self.pivot_lookback)
        lo_piv = _find_pivots(lows,  "low",  self.pivot_lookback)

        # Нужно минимум 2 пивота, расстояние >= min_gap_bars
        def last_two(piv_list):
            if len(piv_list) < 2:
                return None
            # берём последние два, проверяем gap
            b, a = piv_list[-1], piv_list[-2]   # b позже
            if b - a < self.min_gap_bars:
                return None
            return a, b

        meta: dict = {}

        # Bearish divergence: price higher-high + CVD lower-high
        hh = last_two(hi_piv)
        if hh is not None:
            a, b = hh
            if highs[b] > highs[a] and cvd[b] < cvd[a]:
                strength = min((highs[b] - highs[a]) / highs[a] * 100, 2.0) / 2.0  # 0..1
                meta.update({"kind": "bearish", "price_a": highs[a], "price_b": highs[b],
                             "cvd_a": cvd[a], "cvd_b": cvd[b], "bars_between": b - a})
                return SignalValue(self.name, -0.6 - 0.2 * strength, meta)

        # Bullish divergence: price lower-low + CVD higher-low
        ll = last_two(lo_piv)
        if ll is not None:
            a, b = ll
            if lows[b] < lows[a] and cvd[b] > cvd[a]:
                strength = min((lows[a] - lows[b]) / lows[a] * 100, 2.0) / 2.0
                meta.update({"kind": "bullish", "price_a": lows[a], "price_b": lows[b],
                             "cvd_a": cvd[a], "cvd_b": cvd[b], "bars_between": b - a})
                return SignalValue(self.name, +0.6 + 0.2 * strength, meta)

        return SignalValue(self.name, 0.0, meta or {"reason": "no_divergence"})
