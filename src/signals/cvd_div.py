"""CVD-дивергенция на temporal pivot'ах с per-symbol cooldown.

Bullish: price lower-low позже, CVD higher-low в тот же момент → разворот вверх.
Bearish: price higher-high позже, CVD lower-high → разворот вниз.

A6 (Fable audit): emit cooldown per symbol. Один setup → один emit. Хранится
(pivot_a_ts, pivot_b_ts); пока те же два пивота в окне — не повторяем.

Fable также отметил что возвращается bearish первым, игнорируя bullish setup
в том же окне. Фикс: выбираем направление по более поздней pivot_b_ts.
"""
from __future__ import annotations

from .base import BaseSignal, SignalValue


def _find_pivots(values: list[float], mode: str, lookback: int = 3):
    """Строгое неравенство — плато не считаются пивотами."""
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
        # A6: per-symbol last emitted pivot timestamps (pivot_a_ts, pivot_b_ts, kind)
        self._last_emit: dict[str, tuple[int, int, str]] = {}

    async def compute(self, symbol: str, market_state) -> SignalValue:
        c15m = market_state.candles(symbol, "15m")
        cvd  = market_state.cvd_series(symbol, "15m")
        if len(c15m) < 50 or len(cvd) < 50:
            return SignalValue(self.name, 0.0, {"reason": "not_enough_data"})

        n = min(len(c15m), len(cvd))
        c15m = c15m[-n:]
        cvd  = cvd[-n:]
        window = 40
        c15m = c15m[-window:]
        cvd  = cvd[-window:]

        highs = [c.high for c in c15m]
        lows  = [c.low  for c in c15m]

        hi_piv = _find_pivots(highs, "high", self.pivot_lookback)
        lo_piv = _find_pivots(lows,  "low",  self.pivot_lookback)

        def last_two(piv_list):
            if len(piv_list) < 2:
                return None
            b, a = piv_list[-1], piv_list[-2]
            if b - a < self.min_gap_bars:
                return None
            return a, b

        # Собираем оба кандидата
        candidates = []  # (kind, b_ts_index, pivot_a_ts, pivot_b_ts, value, meta)
        hh = last_two(hi_piv)
        if hh is not None:
            a, b = hh
            if highs[b] > highs[a] and cvd[b] < cvd[a]:
                strength = min((highs[b] - highs[a]) / highs[a] * 100, 2.0) / 2.0
                val = -0.6 - 0.2 * strength
                candidates.append(("bearish", b, c15m[a].ts, c15m[b].ts, val, {
                    "kind": "bearish", "price_a": highs[a], "price_b": highs[b],
                    "cvd_a": cvd[a], "cvd_b": cvd[b], "bars_between": b - a,
                }))
        ll = last_two(lo_piv)
        if ll is not None:
            a, b = ll
            if lows[b] < lows[a] and cvd[b] > cvd[a]:
                strength = min((lows[a] - lows[b]) / lows[a] * 100, 2.0) / 2.0
                val = +0.6 + 0.2 * strength
                candidates.append(("bullish", b, c15m[a].ts, c15m[b].ts, val, {
                    "kind": "bullish", "price_a": lows[a], "price_b": lows[b],
                    "cvd_a": cvd[a], "cvd_b": cvd[b], "bars_between": b - a,
                }))

        if not candidates:
            return SignalValue(self.name, 0.0, {"reason": "no_divergence"})

        # A6/Fable: выбираем направление по более поздней pivot_b_ts (recency)
        candidates.sort(key=lambda x: x[3], reverse=True)
        kind, _, pa_ts, pb_ts, value, meta = candidates[0]

        # Cooldown: тот же setup уже эмитился?
        last = self._last_emit.get(symbol)
        if last is not None and last == (pa_ts, pb_ts, kind):
            return SignalValue(self.name, 0.0, {"reason": "already_emitted",
                                                 "pivot_a_ts": pa_ts, "pivot_b_ts": pb_ts})
        self._last_emit[symbol] = (pa_ts, pb_ts, kind)
        return SignalValue(self.name, value, meta)
