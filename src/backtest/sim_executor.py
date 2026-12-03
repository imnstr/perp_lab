from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import AsyncIterator

from ..exchanges.base import ExchangeAdapter, OrderResult


@dataclass
class SimConfig:
    base_slip_bps: float = 1.0      # всегда присутствующий slippage
    k_slip:        float = 50.0     # коэффициент (notional/depth)
    # Hyperliquid tier-0 fees (с их docs/trading/fees на 2026):
    # taker 4.5 bps, maker 1.5 bps. Fable fix: раньше был +1 bp rebate, что неверно.
    commission_bps: float = 4.5
    maker_fee_bps:  float = 1.5


class SimExecutor(ExchangeAdapter):
    """Симулированный executor. Реализует ExchangeAdapter интерфейс,
    но вместо реальных ордеров использует последнюю цену из market_state +
    модель slippage.

    В backtest `data_source=None` — WS методы пустые.
    В paper mode `data_source=HyperliquidAdapter(paper=False)` —
    стримы данных идут с живой биржи, а place_order остаётся симуляцией."""

    def __init__(self, market_state, sim_cfg: SimConfig | None = None,
                 data_source: ExchangeAdapter | None = None):
        self.market_state = market_state
        self.sim = sim_cfg or SimConfig()
        self.realized_pnl: float = 0.0
        self.total_fees:   float = 0.0
        self._next_id = 0
        self.data_source = data_source

    def _oid(self) -> str:
        self._next_id += 1
        return f"sim-{self._next_id}"

    def _fill_price(self, symbol: str, side: str, size: float, post_only: bool) -> float:
        """A7 (Fable fix): maker fill на reference price (нет slip), taker — через slip model.
        Старая реализация давала sell'у штраф 0.3 bps из-за sign-типа формулы."""
        price = self.market_state.last_price(symbol) or self.market_state.mid(symbol)
        if price is None or price <= 0:
            raise RuntimeError(f"sim: no reference price for {symbol}")
        if post_only:
            # Maker fills at reference (midprice-equivalent). Fee всё равно платится отдельно.
            return price
        notional = size * price
        bids_notional, asks_notional = self.market_state.depth(symbol, 20)
        depth = asks_notional if side == "buy" else bids_notional
        if depth <= 0:
            depth = notional * 10
        slip_bps = self.sim.base_slip_bps + self.sim.k_slip * (notional / depth)
        slip_bps = min(slip_bps, 200.0)  # cap 2%
        sign = +1 if side == "buy" else -1
        return price * (1 + sign * slip_bps / 10_000)

    async def place_order(
        self, symbol: str, side: str, size: float,
        price: float | None = None, reduce_only: bool = False, post_only: bool = False,
    ) -> OrderResult:
        try:
            fill = self._fill_price(symbol, side, size, post_only)
        except RuntimeError:
            return OrderResult(order_id=self._oid(), symbol=symbol, side=side,
                               size=size, price=price, status="no_price")

        # fees: оба вида — положительный расход (maker fee теперь не rebate).
        rate = (self.sim.maker_fee_bps if post_only else self.sim.commission_bps) / 10_000
        fee = abs(size) * fill * rate
        self.total_fees += fee

        return OrderResult(
            order_id=self._oid(), symbol=symbol, side=side, size=size,
            price=fill, status="filled", fee_usd=fee,
        )

    async def cancel_order(self, order_id: str, symbol: str) -> bool:
        return True

    async def get_positions(self):
        return []

    async def get_funding_rate(self, symbol: str) -> float:
        return 0.0

    async def stream_trades(self, symbol: str) -> AsyncIterator[dict]:
        if self.data_source is None:
            if False: yield {}
            return
        async for m in self.data_source.stream_trades(symbol):
            yield m

    async def stream_book(self, symbol: str) -> AsyncIterator[dict]:
        if self.data_source is None:
            if False: yield {}
            return
        async for m in self.data_source.stream_book(symbol):
            yield m

    async def stream_liquidations(self, symbol: str) -> AsyncIterator[dict]:
        if self.data_source is None:
            if False: yield {}
            return
        async for m in self.data_source.stream_liquidations(symbol):
            yield m

    async def stream_funding(self, symbol: str) -> AsyncIterator[dict]:
        if self.data_source is None:
            if False: yield {}
            return
        async for m in self.data_source.stream_funding(symbol):
            yield m

    async def stream_ctx(self, symbol: str) -> AsyncIterator[dict]:
        if self.data_source is None:
            if False: yield {}
            return
        async for m in self.data_source.stream_ctx(symbol):
            yield m
