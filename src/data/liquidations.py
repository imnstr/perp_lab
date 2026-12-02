from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from typing import Literal


Side = Literal["long", "short"]   # сторона позиции, которую ликвиднули


@dataclass
class Liquidation:
    ts:       float
    symbol:   str
    side:     Side
    size:     float    # в контрактах / базовой монете
    price:    float
    notional: float    # size * price в USD

    @classmethod
    def from_raw(cls, symbol: str, ts: float, side: Side, size: float, price: float) -> "Liquidation":
        return cls(ts=ts, symbol=symbol, side=side,
                   size=size, price=price, notional=size * price)


class LiquidationStore:
    """Stream buffer ликвидаций per symbol + отметка последнего cascade.

    Хранит события за последние `retention_s` секунд, старые дропаются
    при каждом добавлении, чтобы не раздувать память."""

    def __init__(self, symbols: list[str], retention_s: int = 3600, maxlen: int = 20_000):
        self.retention_s = retention_s
        self._events: dict[str, deque[Liquidation]] = {
            s: deque(maxlen=maxlen) for s in symbols
        }
        self._last_cascade_ts: dict[str, float | None] = {s: None for s in symbols}

    def add(self, liq: Liquidation):
        q = self._events[liq.symbol]
        q.append(liq)
        self._prune(liq.symbol, now=liq.ts)

    def _prune(self, symbol: str, now: float):
        q = self._events[symbol]
        cutoff = now - self.retention_s
        while q and q[0].ts < cutoff:
            q.popleft()

    def in_window(self, symbol: str, from_ts: float, to_ts: float) -> list[Liquidation]:
        return [l for l in self._events[symbol] if from_ts <= l.ts <= to_ts]

    def notional_by_side(self, symbol: str, from_ts: float, to_ts: float) -> dict[Side, float]:
        totals: dict[Side, float] = {"long": 0.0, "short": 0.0}
        for l in self.in_window(symbol, from_ts, to_ts):
            totals[l.side] += l.notional
        return totals

    def mark_cascade(self, symbol: str, ts: float | None = None):
        self._last_cascade_ts[symbol] = ts if ts is not None else time.time()

    def last_cascade_ts(self, symbol: str) -> float | None:
        return self._last_cascade_ts[symbol]

    def detect_cascade(
        self,
        symbol: str,
        now: float | None = None,
        hot_window_s: int = 300,
        baseline_window_s: int = 900,
        multiplier: float = 3.0,
        min_notional: float = 50_000,
    ) -> Side | None:
        """Возвращает сторону cascade'а, если notional в hot_window (последние
        `hot_window_s` секунд) превышает `multiplier` × средний notional за
        baseline период, который предшествует hot_window (не пересекается с ним).
        Базовый период = `baseline_window_s` сек до начала hot_window."""
        now = now if now is not None else time.time()
        hot_end   = now
        hot_start = now - hot_window_s
        base_end   = hot_start
        base_start = hot_start - baseline_window_s

        hot  = self.notional_by_side(symbol, hot_start, hot_end)
        base = self.notional_by_side(symbol, base_start, base_end)
        # средний notional за hot_window_s в пределах baseline периода
        n_slots = max(1, baseline_window_s / hot_window_s)
        avg_long  = base["long"]  / n_slots
        avg_short = base["short"] / n_slots

        if hot["long"] > min_notional and hot["long"] > multiplier * avg_long:
            self.mark_cascade(symbol, now)
            return "long"
        if hot["short"] > min_notional and hot["short"] > multiplier * avg_short:
            self.mark_cascade(symbol, now)
            return "short"
        return None
