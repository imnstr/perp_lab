from __future__ import annotations
import time
from .base import BaseSignal, SignalValue


class LiquidationHunt(BaseSignal):
    """Cascade liquidations в одну сторону → контра-вход."""
    name = "liq_hunt"

    async def compute(self, symbol: str, market_state) -> SignalValue:
        now = time.time()
        hot_window_s  = 300
        base_window_s = 900

        hot = market_state.liquidations_in_window(symbol, now - hot_window_s, now)
        base = market_state.liquidations_in_window(
            symbol, now - hot_window_s - base_window_s, now - hot_window_s,
        )

        hot_long  = sum(l.notional for l in hot  if l.side == "long")
        hot_short = sum(l.notional for l in hot  if l.side == "short")
        base_long  = sum(l.notional for l in base if l.side == "long")
        base_short = sum(l.notional for l in base if l.side == "short")
        # средний notional за hot_window_s в baseline периоде
        n_slots = max(1, base_window_s / hot_window_s)
        avg_long  = base_long  / n_slots
        avg_short = base_short / n_slots

        value = 0.0
        meta: dict = {"hot_long": hot_long, "hot_short": hot_short,
                      "avg_long": avg_long, "avg_short": avg_short}

        if hot_long > 50_000 and hot_long > 3 * avg_long:
            value = +0.8
            meta["cascade"] = "long_liq"
        elif hot_short > 50_000 and hot_short > 3 * avg_short:
            value = -0.8
            meta["cascade"] = "short_liq"

        last_cascade_ts = market_state.last_liq_cascade_ts(symbol)
        if last_cascade_ts and (now - last_cascade_ts) < 600:
            decay = 1 - (now - last_cascade_ts) / 600
            meta["decay"] = decay
            # поддерживаем предыдущий cascade если новый не сработал
            if value == 0.0:
                # прошлое направление неизвестно без хранения — консервативно 0
                pass

        return SignalValue(self.name, value, meta)
