"""OI change signal — mean-reversion contra на growth open interest.

Fable-аудит (2026-12-03): единственный сигнал survived multiple-testing correction.
IC = -0.219, t-stat = -4.5 (per-symbol) и -4.5 (cross-sectional) на всех 8 символах.
Эмпирически: рост OI → цена падает в следующий час (новые шорты заходят,
spot не держит).

Формула:
    oi_change_60m = log(OI_t / OI_{t-60m}) × 100   % изменения OI
    rolling_std_24h = pstdev(oi_change_60m за последние 24h)
    z = oi_change_60m / rolling_std_24h
    value = -tanh(z / 1.5)     # negative sign: growth → short signal

Threshold emit |z| > 1.0 чтобы не шуметь.
"""
from __future__ import annotations

import math
import statistics
from collections import deque

from .base import BaseSignal, SignalValue


class OiChange(BaseSignal):
    name = "oi_change"

    def __init__(self, change_window_minutes: int = 60,
                 z_window_hours: int = 24,
                 emit_threshold: float = 1.0):
        self.change_window_minutes = change_window_minutes
        self.z_window_hours = z_window_hours
        self.emit_threshold = emit_threshold
        # Per-symbol история oi_change для rolling σ
        # maxlen = 24h × 60min / change_window ≈ 24 последних значений для 60m window
        slots = max(24, int(z_window_hours * 60 / change_window_minutes))
        self._history: dict[str, deque[float]] = {}
        self._slots = slots

    async def compute(self, symbol: str, market_state) -> SignalValue:
        if symbol not in self._history:
            self._history[symbol] = deque(maxlen=self._slots)

        change = market_state.oi_change_pct(symbol, self.change_window_minutes)
        if change is None:
            return SignalValue(self.name, 0.0, {"reason": "no_oi_history"})

        hist = self._history[symbol]
        hist.append(change)

        if len(hist) < 5:
            return SignalValue(self.name, 0.0, {"change_pct": change, "reason": "warmup"})

        sigma = statistics.pstdev(hist)
        if sigma <= 0:
            return SignalValue(self.name, 0.0, {"change_pct": change, "reason": "zero_sigma"})

        z = change / sigma
        meta = {"change_pct": change, "sigma": sigma, "z": z, "n_samples": len(hist)}

        if abs(z) < self.emit_threshold:
            return SignalValue(self.name, 0.0, meta | {"reason": "below_threshold"})

        # negative sign: OI растёт → short signal
        value = -math.tanh(z / 1.5)
        return SignalValue(self.name, value, meta)
