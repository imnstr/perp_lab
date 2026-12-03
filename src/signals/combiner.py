from __future__ import annotations
from dataclasses import dataclass
from .base import BaseSignal, SignalValue


@dataclass
class CombinerResult:
    conviction: float
    breakdown:  dict[str, float]
    meta:       dict[str, dict]


class Combiner:
    """Взвешенная сумма сигналов. hard cap на |weight_i| ≤ 0.35.
    Веса читаются из конфига и hot-reload'ятся через subscribe."""

    def __init__(self, signals: list[BaseSignal], weights: dict[str, float],
                 enabled: dict[str, bool], threshold_entry: float):
        self.signals        = signals
        self.weights        = weights
        self.enabled        = enabled
        self.threshold_entry = threshold_entry

    def on_config_change(self, cfg):
        self.weights         = cfg.signals.weights
        self.enabled         = cfg.signals.enabled
        self.threshold_entry = cfg.signals.threshold_entry

    async def compute(self, symbol: str, market_state) -> CombinerResult:
        breakdown: dict[str, float] = {}
        meta:      dict[str, dict]  = {}
        total = 0.0

        for sig in self.signals:
            if not self.enabled.get(sig.name, False):
                continue
            w = min(abs(self.weights.get(sig.name, 0.0)), 0.35)
            if w == 0:
                continue
            raw: SignalValue = await sig.compute(symbol, market_state)
            breakdown[sig.name] = raw.value
            meta[sig.name]      = raw.meta or {}
            total += w * raw.value

        total = max(-1.0, min(1.0, total))
        return CombinerResult(total, breakdown, meta)
