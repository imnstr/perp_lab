from __future__ import annotations
from .base import BaseSignal, SignalValue


class BookImbalance(BaseSignal):
    """EMA-сглаживание imbalance топ-20 уровней ордербука."""
    name = "book_imb"

    async def compute(self, symbol: str, market_state) -> SignalValue:
        imb_ema = market_state.book_imbalance_ema(symbol)
        if imb_ema is None:
            return SignalValue(self.name, 0.0, {"reason": "no_book"})

        if imb_ema > 0.3:
            return SignalValue(self.name, +0.5, {"imb": imb_ema})
        if imb_ema < -0.3:
            return SignalValue(self.name, -0.5, {"imb": imb_ema})
        return SignalValue(self.name, 0.0, {"imb": imb_ema})
