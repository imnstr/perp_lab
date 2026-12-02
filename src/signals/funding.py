from __future__ import annotations

import statistics

from .base import BaseSignal, SignalValue


class FundingBias(BaseSignal):
    """Экстремальный funding = контра-сигнал."""
    name = "funding"

    async def compute(self, symbol: str, market_state) -> SignalValue:
        series = market_state.funding_series(symbol)
        if len(series) < 21:
            return SignalValue(self.name, 0.0, {"reason": "not_enough_data"})
        window = series[-21:]
        current = window[-1]
        history = window[:-1]
        median  = statistics.median(history)
        sigma   = statistics.pstdev(history)
        if sigma == 0:
            return SignalValue(self.name, 0.0, {})

        z = (current - median) / sigma
        regime = market_state.last_regime(symbol)
        strength = 0.7 if regime in ("range", "chop") else 0.3

        if z > 2.0:
            return SignalValue(self.name, -strength, {"z": z, "current": current})
        if z < -2.0:
            return SignalValue(self.name, +strength, {"z": z, "current": current})
        return SignalValue(self.name, 0.0, {"z": z})
