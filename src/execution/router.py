from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Literal

from ..exchanges.base import ExchangeAdapter, OrderResult


Side    = Literal["long", "short", "buy", "sell"]
Urgency = Literal["normal", "urgent", "immediate"]


@dataclass
class OrderRequest:
    symbol:       str
    side:         Side                # long/short = наше направление; buy/sell = raw exchange
    notional_usd: float
    reference_price: float            # mid или last — база для limit calc
    reduce_only:  bool  = False
    urgency:      Urgency = "normal"
    limit_price:  float | None = None  # если задан — используем вместо расчётного
    client_tag:   str | None   = None  # для логирования


@dataclass
class ExecutionReport:
    request:   OrderRequest
    orders:    list[OrderResult] = field(default_factory=list)
    strategy:  str = ""
    filled_usd: float = 0.0
    notes:     list[str] = field(default_factory=list)

    @property
    def filled_fraction(self) -> float:
        return self.filled_usd / self.request.notional_usd if self.request.notional_usd else 0.0

    @property
    def avg_fill_price(self) -> float:
        """Взвешенная средняя цена по filled ордерам (по size)."""
        total_sz = 0.0
        total_px = 0.0
        for o in self.orders:
            if o.status not in ("filled", "filled_paper") or o.price is None:
                continue
            total_sz += abs(o.size)
            total_px += abs(o.size) * o.price
        return total_px / total_sz if total_sz > 0 else 0.0

    @property
    def total_fees_usd(self) -> float:
        return sum(o.fee_usd for o in self.orders)


class ExecutionRouter:
    """Выбирает стратегию исполнения и делегирует соответствующему модулю.

    Rules (из LOOP_PROMPT Фаза 2):
      - size < $20 AND non-urgent → maker (post-only)
      - size ≥ $20 AND size < $200 → iceberg
      - size ≥ $200 → TWAP
      - reduce_only OR urgency=immediate → market tap
    """

    SMALL_MAX  = 20.0
    MEDIUM_MAX = 200.0

    def __init__(self, adapter: ExchangeAdapter, cfg):
        self.adapter = adapter
        self.cfg     = cfg
        # ленивый импорт чтобы разорвать циклы модулей
        from .maker   import MakerExecutor
        from .iceberg import IcebergExecutor
        from .twap    import TwapExecutor
        from .market  import MarketExecutor
        self._maker   = MakerExecutor(adapter, cfg)
        self._iceberg = IcebergExecutor(adapter, cfg)
        self._twap    = TwapExecutor(adapter, cfg)
        self._market  = MarketExecutor(adapter, cfg)

    def on_config_change(self, cfg):
        self.cfg = cfg
        for ex in (self._maker, self._iceberg, self._twap, self._market):
            ex.on_config_change(cfg)

    def _choose_strategy(self, req: OrderRequest) -> str:
        if req.urgency == "immediate" or req.reduce_only:
            return "market"
        size = req.notional_usd
        if size < self.SMALL_MAX and req.urgency != "urgent":
            return "maker"
        if size < self.MEDIUM_MAX:
            return "iceberg"
        return "twap"

    async def execute(self, req: OrderRequest) -> ExecutionReport:
        strategy = self._choose_strategy(req)
        report = ExecutionReport(request=req, strategy=strategy)

        executor_map = {
            "maker":   self._maker,
            "iceberg": self._iceberg,
            "twap":    self._twap,
            "market":  self._market,
        }
        executor = executor_map[strategy]
        try:
            await executor.run(req, report)
        except Exception as e:
            report.notes.append(f"executor {strategy} raised: {e}")
        return report


# Совместимость с CompositeStrategy:
# нормализатор side → raw-формат адаптера.
def normalize_side(side: Side) -> str:
    if side in ("long", "buy"):
        return "buy"
    if side in ("short", "sell"):
        return "sell"
    raise ValueError(f"bad side {side}")
