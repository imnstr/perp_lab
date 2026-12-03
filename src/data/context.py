"""CtxStore — хранилище derivatives context (funding / OI / premium / mark/oracle).

Один из главных источников edge на perps по Fable-аудиту — OI change 60m
имеет IC -0.219 (t=-4.5) на forward returns, работает на всех 8 символах.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass


@dataclass
class CtxPoint:
    ts:            float
    mark_px:       float | None
    oracle_px:     float | None
    funding:       float
    open_interest: float
    premium:       float | None


class CtxStore:
    """Rolling store ctx events per symbol. maxlen ~ 4000 для 24h при 30s-cadence."""

    def __init__(self, symbols: list[str], maxlen: int = 4000):
        self._hist: dict[str, deque[CtxPoint]] = {s: deque(maxlen=maxlen) for s in symbols}

    def add(self, symbol: str, mark_px, oracle_px, funding: float, oi: float,
            premium=None, ts: float | None = None):
        ts = ts if ts is not None else time.time()
        self._hist[symbol].append(CtxPoint(
            ts=ts, mark_px=mark_px, oracle_px=oracle_px,
            funding=funding, open_interest=oi, premium=premium,
        ))

    def last(self, symbol: str) -> CtxPoint | None:
        q = self._hist[symbol]
        return q[-1] if q else None

    def series(self, symbol: str, field: str, n: int | None = None) -> list[float]:
        q = self._hist[symbol]
        vals = [getattr(p, field) for p in q if getattr(p, field) is not None]
        if n is None or n >= len(vals):
            return vals
        return vals[-n:]

    def oi_at_minutes_ago(self, symbol: str, minutes: int) -> float | None:
        """Возвращает OI значение около ts - minutes*60 секунд назад."""
        q = self._hist[symbol]
        if not q:
            return None
        target_ts = q[-1].ts - minutes * 60
        # идем с конца чтобы найти first p где p.ts <= target_ts
        for p in reversed(q):
            if p.ts <= target_ts:
                return p.open_interest
        return None
