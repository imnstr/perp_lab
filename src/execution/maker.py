from __future__ import annotations

import asyncio

from .base import BaseExecutor
from .router import OrderRequest, ExecutionReport, normalize_side


class MakerExecutor(BaseExecutor):
    """Post-only лимит на один tick внутри спреда с нашей стороны.
    Если rejected (цена пересекла) — отодвигаем на 1 tick и ретраим."""

    async def run(self, req: OrderRequest, report: ExecutionReport):
        side        = normalize_side(req.side)
        retries     = self.cfg.execution.post_only_retry_cnt
        max_slip    = self.cfg.execution.max_slippage_bps
        reference   = req.reference_price
        tick        = self._tick_size(reference)

        price = req.limit_price if req.limit_price is not None else self._initial_price(side, reference, tick)
        size  = req.notional_usd / reference

        for attempt in range(retries + 1):
            order = await self.adapter.place_order(
                symbol=req.symbol, side=side, size=size, price=price,
                reduce_only=req.reduce_only, post_only=True,
            )
            report.orders.append(order)
            if order.status in ("filled", "filled_paper"):
                report.filled_usd += req.notional_usd
                return
            if order.status in ("rejected", "post_only_rejected"):
                # цена пересеклась с противоположной стороной — отодвигаем
                price = self._shift(price, side, tick)
                slip_bps = abs(price - reference) / reference * 10_000
                if slip_bps > max_slip:
                    report.notes.append(f"maker abort, slip {slip_bps:.1f}bps > {max_slip}")
                    return
                await asyncio.sleep(0.2)
                continue
            report.notes.append(f"maker unknown status={order.status}")
            return
        report.notes.append(f"maker out of retries ({retries})")

    @staticmethod
    def _tick_size(price: float) -> float:
        # грубая оценка tick — 1bp от цены, биржа может скорректировать
        return max(0.01, price * 0.0001)

    @staticmethod
    def _initial_price(side: str, reference: float, tick: float) -> float:
        # для buy — ставим чуть ниже mid (под bid), для sell — чуть выше (над ask)
        return reference - tick if side == "buy" else reference + tick

    @staticmethod
    def _shift(current: float, side: str, tick: float) -> float:
        # отодвигаем в сторону менее агрессивной цены, чтобы не стать тейкером
        return current - tick if side == "buy" else current + tick
