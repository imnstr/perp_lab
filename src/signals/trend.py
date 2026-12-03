from __future__ import annotations
import numpy as np
from .base import BaseSignal, SignalValue


class TrendBias(BaseSignal):
    name = "trend"

    async def compute(self, symbol: str, market_state) -> SignalValue:
        regime = market_state.last_regime(symbol)
        if regime != "trend":
            return SignalValue(self.name, 0.0, {"inactive": True, "regime": regime})

        c1h = market_state.candles(symbol, "1h")
        if len(c1h) < 200:
            return SignalValue(self.name, 0.0, {"reason": "not_enough_data"})
        closes = np.array([c.close for c in c1h], dtype=float)

        ema50  = _ema(closes, 50)[-1]
        ema200 = _ema(closes, 200)[-1]
        slope50 = (_ema(closes, 50)[-1] - _ema(closes, 50)[-10]) / 10
        price  = closes[-1]

        donch_high = closes[-20:].max()
        donch_low  = closes[-20:].min()

        value = 0.0
        if price > ema50 > ema200 and slope50 > 0:
            value = 0.7
            if price >= donch_high * 0.998:
                value = 1.0
        elif price < ema50 < ema200 and slope50 < 0:
            value = -0.7
            if price <= donch_low * 1.002:
                value = -1.0
        return SignalValue(self.name, value, {
            "ema50": ema50, "ema200": ema200, "slope50": slope50,
            "donch_high": donch_high, "donch_low": donch_low,
        })


def _ema(arr, period):
    alpha = 2 / (period + 1)
    out = np.zeros_like(arr)
    out[0] = arr[0]
    for i in range(1, len(arr)):
        out[i] = alpha * arr[i] + (1 - alpha) * out[i - 1]
    return out
