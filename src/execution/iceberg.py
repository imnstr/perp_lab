from __future__ import annotations

import asyncio

from .base import BaseExecutor
from .router import OrderRequest, ExecutionReport, normalize_side


class IcebergExecutor(BaseExecutor):
    """Дробит заказ на N кусков, шлёт последовательно через maker-pathway.
    Каждый кусок — post-only, но при частичном fill'е или reject переходит
    на taker через market leg (чтобы заказ не застрял)."""

    async def run(self, req: OrderRequest, report: ExecutionReport):
        side     = normalize_side(req.side)
        n_slices = max(2, self.cfg.execution.iceberg_slices)
        slice_usd = req.notional_usd / n_slices
        reference = req.reference_price
        tick = max(0.01, reference * 0.0001)

        for i in range(n_slices):
            slice_price = reference - tick if side == "buy" else reference + tick
            size = slice_usd / reference
            order = await self.adapter.place_order(
                symbol=req.symbol, side=side, size=size, price=slice_price,
                reduce_only=req.reduce_only, post_only=True,
            )
            report.orders.append(order)
            if order.status in ("filled", "filled_paper"):
                report.filled_usd += slice_usd
            else:
                # одиночный fallback на market для этого куска
                fallback = await self.adapter.place_order(
                    symbol=req.symbol, side=side, size=size, price=None,
                    reduce_only=req.reduce_only, post_only=False,
                )
                report.orders.append(fallback)
                if fallback.status in ("filled", "filled_paper"):
                    report.filled_usd += slice_usd
                else:
                    report.notes.append(f"iceberg slice {i} unfilled")
                    break
            await asyncio.sleep(0.5)
