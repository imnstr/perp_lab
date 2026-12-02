"""Stat-arb lead-lag сигнал.

Торгует отклонение ratio симбола к лидеру от скользящего среднего.
Идея: если ETH/BTC ratio уходит ниже среднего на 2σ → ETH недооценён
относительно BTC → лонг ETH (ждём возврата к среднему).

Только для не-лидеров. Для BTC возвращает 0.
"""
from __future__ import annotations

import statistics

from .base import BaseSignal, SignalValue


class PairZScore(BaseSignal):
    name = "pair_zscore"

    def __init__(self, leader: str = "BTC", window_hours: int = 48,
                 z_entry: float = 2.0, z_cap: float = 4.0):
        self.leader = leader
        self.window_hours = window_hours
        self.z_entry = z_entry
        self.z_cap   = z_cap

    async def compute(self, symbol: str, market_state) -> SignalValue:
        if symbol == self.leader:
            return SignalValue(self.name, 0.0, {"reason": "symbol_is_leader"})

        sym_candles = market_state.candles(symbol, "1h")
        lead_candles = market_state.candles(self.leader, "1h")
        n = min(len(sym_candles), len(lead_candles), self.window_hours + 1)
        if n < 20:
            return SignalValue(self.name, 0.0, {"reason": "not_enough_data"})

        sym_c  = [c.close for c in sym_candles[-n:]]
        lead_c = [c.close for c in lead_candles[-n:]]
        if any(p <= 0 for p in lead_c):
            return SignalValue(self.name, 0.0, {"reason": "bad_prices"})

        ratios = [s / l for s, l in zip(sym_c, lead_c)]
        current = ratios[-1]
        history = ratios[:-1]
        mean = statistics.mean(history)
        sigma = statistics.pstdev(history)
        if sigma == 0:
            return SignalValue(self.name, 0.0, {"reason": "zero_variance"})

        z = (current - mean) / sigma

        # Вход на reversion: z < -z_entry → ratio низко → лонг symbol
        value = 0.0
        if z <= -self.z_entry:
            # масштабируем: -2 → 0.6, -4+ → 1.0
            magnitude = min((abs(z) - self.z_entry) / (self.z_cap - self.z_entry), 1.0)
            value = 0.6 + 0.4 * magnitude
        elif z >= self.z_entry:
            magnitude = min((abs(z) - self.z_entry) / (self.z_cap - self.z_entry), 1.0)
            value = -(0.6 + 0.4 * magnitude)

        return SignalValue(self.name, value, {
            "z": z, "ratio": current, "mean": mean, "sigma": sigma,
        })
