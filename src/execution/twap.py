from __future__ import annotations

import asyncio

from .base import BaseExecutor
from .router import OrderRequest, ExecutionReport, normalize_side


class TwapExecutor(BaseExecutor):
    """Time-weighted average price — распределяет заказ равными кусками
    по заданному временному окну. Для крупных заказов ($200+).
    Кусков столько же что у iceberg, но между ними выдерживается интервал
    (window / slices) — не мгновенный pipeline а расписание."""

    async def run(self, req: OrderRequest, report: ExecutionReport):
        side        = normalize_side(req.side)
        n_slices    = max(3, self.cfg.execution.iceberg_slices)
        window_min  = self.cfg.execution.twap_duration_min
        slice_delay = max(1.0, (window_min * 60) / n_slices)

        slice_usd   = req.notional_usd / n_slices
        reference   = req.reference_price
        tick        = max(0.01, reference * 0.0001)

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
                fallback = await self.adapter.place_order(
                    symbol=req.symbol, side=side, size=size, price=None,
                    reduce_only=req.reduce_only, post_only=False,
                )
                report.orders.append(fallback)
                if fallback.status in ("filled", "filled_paper"):
                    report.filled_usd += slice_usd
                else:
                    report.notes.append(f"twap slice {i} unfilled")

            if i < n_slices - 1:
                await asyncio.sleep(slice_delay)
