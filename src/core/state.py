from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Literal


Side = Literal["long", "short"]


@dataclass
class Position:
    symbol:       str
    side:         Side
    entry_price:  float
    size_contracts: float
    notional_usd: float
    opened_ts:    float
    stop_price:   float | None = None
    take_price:   float | None = None
    peak_pnl_usd: float = 0.0
    open_fees_usd: float = 0.0   # комиссии на вход, вычитаются из realized PnL на закрытии
    peak_price:   float | None = None  # для trailing stop — экстремум favorable price


@dataclass
class EquitySnapshot:
    ts:            float
    equity_usd:    float
    realized_usd:  float
    unrealized_usd: float
    open_positions: int


class SharedState:
    def __init__(self, starting_equity_usd: float):
        self.starting_equity_usd = starting_equity_usd
        self.realized_pnl_usd: float = 0.0
        self.peak_equity_usd:  float = starting_equity_usd
        self.trading_enabled:  bool  = True
        self.pause_until_ts:   float = 0.0
        self.pause_reason:     str | None = None

        self.positions:     dict[str, Position]    = {}
        self.pending_orders: dict[str, dict]       = {}
        self.history:       list[EquitySnapshot]   = []

        self._lock = asyncio.Lock()

    async def with_lock(self):
        return self._lock

    def current_equity_usd(self) -> float:
        unreal = sum(p.peak_pnl_usd for p in self.positions.values())
        return self.starting_equity_usd + self.realized_pnl_usd + unreal

    def total_notional_usd(self) -> float:
        return sum(abs(p.notional_usd) for p in self.positions.values())

    def drawdown_pct(self) -> float:
        eq = self.current_equity_usd()
        if self.peak_equity_usd <= 0:
            return 0
        return (eq - self.peak_equity_usd) / self.peak_equity_usd * 100

    def snapshot(self) -> EquitySnapshot:
        eq = self.current_equity_usd()
        self.peak_equity_usd = max(self.peak_equity_usd, eq)
        snap = EquitySnapshot(
            ts=time.time(),
            equity_usd=eq,
            realized_usd=self.realized_pnl_usd,
            unrealized_usd=sum(p.peak_pnl_usd for p in self.positions.values()),
            open_positions=len(self.positions),
        )
        self.history.append(snap)
        if len(self.history) > 10_000:
            self.history = self.history[-5_000:]
        return snap

    def kill(self, reason: str):
        self.trading_enabled = False
        self.pause_until_ts  = float("inf")
        self.pause_reason    = reason
