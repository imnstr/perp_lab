from __future__ import annotations
from dataclasses import dataclass


@dataclass
class SizingResult:
    notional_usd: float
    adjustments:  dict


class Sizer:
    def __init__(self, base_size_pct: float, kelly_fraction: float):
        self.base_size_pct  = base_size_pct
        self.kelly_fraction = kelly_fraction

    def on_config_change(self, cfg):
        self.base_size_pct  = cfg.risk.base_size_pct
        self.kelly_fraction = cfg.risk.kelly_fraction

    def size(
        self,
        equity_usd: float,
        conviction: float,
        vol_adjustment: float,
        correlation_penalty: float,
    ) -> SizingResult:
        base = equity_usd * self.base_size_pct / 100
        notional = (
            base
            * min(1.0, abs(conviction))
            * self.kelly_fraction
            * vol_adjustment
            * (1 - correlation_penalty)
        )
        return SizingResult(
            notional_usd=max(0.0, notional),
            adjustments={
                "base":          base,
                "conviction":    conviction,
                "kelly":         self.kelly_fraction,
                "vol_adj":       vol_adjustment,
                "corr_penalty":  correlation_penalty,
            },
        )
