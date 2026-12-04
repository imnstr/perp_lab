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
    """Rolling store ctx events per symbol, one point per `bucket_s` seconds.

    The feed pushes roughly one event per second per symbol (measured
    0.6–1.2/s on 2026-12-04), not one per 30 s as first assumed. Appending
    every event to a 4000-slot deque kept only 55–110 minutes, so the 60-minute
    OI lookback behind `oi_change` was missing part or all of the time. Now the
    newest event of each bucket replaces the previous one: `last()` is still the
    latest event, and 6000 slots x 15 s = 25 h of history."""

    def __init__(self, symbols: list[str], maxlen: int = 6000, bucket_s: float = 15.0):
        self.bucket_s = bucket_s
        self._hist: dict[str, deque[CtxPoint]] = {s: deque(maxlen=maxlen) for s in symbols}

    def add(self, symbol: str, mark_px, oracle_px, funding: float, oi: float,
            premium=None, ts: float | None = None):
        ts = ts if ts is not None else time.time()
        point = CtxPoint(
            ts=ts, mark_px=mark_px, oracle_px=oracle_px,
            funding=funding, open_interest=oi, premium=premium,
        )
        q = self._hist[symbol]
        if q and int(q[-1].ts // self.bucket_s) == int(ts // self.bucket_s):
            q[-1] = point
        else:
            q.append(point)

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
