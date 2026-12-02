from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass


@dataclass
class FundingPoint:
    ts:   int
    rate: float          # 8h funding rate as fraction (0.0001 = 0.01%)


class FundingStore:
    """Rolling funding history per symbol. Хранит последние N точек
    (достаточно для rolling median/std + spike detection)."""

    def __init__(self, symbols: list[str], window: int = 50):
        self.window = window
        self._hist: dict[str, deque[FundingPoint]] = {
            s: deque(maxlen=window) for s in symbols
        }
        self._spike_until: dict[str, float] = {s: 0.0 for s in symbols}

    def add(self, symbol: str, rate: float, ts: int | None = None):
        ts = ts if ts is not None else int(time.time())
        hist = self._hist[symbol]
        if hist and hist[-1].ts == ts:
            hist[-1] = FundingPoint(ts, rate)
        else:
            hist.append(FundingPoint(ts, rate))

    def series(self, symbol: str, n: int | None = None) -> list[float]:
        hist = self._hist[symbol]
        if n is None or n >= len(hist):
            return [p.rate for p in hist]
        return [p.rate for p in list(hist)[-n:]]

    def last(self, symbol: str) -> FundingPoint | None:
        h = self._hist[symbol]
        return h[-1] if h else None

    def spike_detected(self, symbol: str, delta_threshold: float) -> bool:
        """True если последняя точка отклонилась от предпоследней больше чем на
        delta_threshold (абсолютный скачок funding rate между интервалами)."""
        h = self._hist[symbol]
        if len(h) < 2:
            return False
        return abs(h[-1].rate - h[-2].rate) >= delta_threshold

    def mark_spike(self, symbol: str, pause_seconds: float):
        self._spike_until[symbol] = time.time() + pause_seconds

    def is_paused(self, symbol: str) -> bool:
        return time.time() < self._spike_until[symbol]

    def pause_remaining_s(self, symbol: str) -> float:
        remaining = self._spike_until[symbol] - time.time()
        return max(0.0, remaining)
