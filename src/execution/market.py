from __future__ import annotations

from .base import BaseExecutor
from .router import OrderRequest, ExecutionReport, normalize_side


class MarketExecutor(BaseExecutor):
    """Market tap — срочное исполнение. Используется при reduce_only
    (закрытие позиции по стопу/тейку) и urgency=immediate."""

    async def run(self, req: OrderRequest, report: ExecutionReport):
        side = normalize_side(req.side)
        size = req.notional_usd / req.reference_price
        order = await self.adapter.place_order(
            symbol=req.symbol,
            side=side,
            size=size,
            price=None,
            reduce_only=req.reduce_only,
            post_only=False,
        )
        report.orders.append(order)
        if order.status in ("filled", "filled_paper"):
            report.filled_usd += req.notional_usd
        else:
            report.notes.append(f"market order status={order.status}")
