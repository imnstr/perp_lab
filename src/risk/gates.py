from __future__ import annotations
import time
from dataclasses import dataclass


@dataclass
class GateDecision:
    allowed: bool
    reason:  str | None
    size_multiplier: float = 1.0


class RiskGates:
    def __init__(self, cfg):
        self.cfg = cfg
        self._day_pnl_anchor   = 0.0
        self._week_pnl_anchor  = 0.0
        self._day_anchor_ts    = time.time()
        self._week_anchor_ts   = time.time()

    def on_config_change(self, cfg):
        self.cfg = cfg

    def _maybe_roll_anchors(self, realized: float):
        now = time.time()
        if now - self._day_anchor_ts > 86400:
            self._day_anchor_ts  = now
            self._day_pnl_anchor = realized
        if now - self._week_anchor_ts > 604800:
            self._week_anchor_ts  = now
            self._week_pnl_anchor = realized

    def check_drawdown(self, state) -> GateDecision:
        self._maybe_roll_anchors(state.realized_pnl_usd)
        equity = state.current_equity_usd()
        starting = state.starting_equity_usd
        day_pnl_pct  = (state.realized_pnl_usd - self._day_pnl_anchor)  / starting * 100
        week_pnl_pct = (state.realized_pnl_usd - self._week_pnl_anchor) / starting * 100
        total_dd_pct = (equity - state.peak_equity_usd) / state.peak_equity_usd * 100

        dd = self.cfg.risk.drawdown
        if day_pnl_pct < -dd.daily_pct:
            return GateDecision(False, f"daily_dd {day_pnl_pct:.1f}%")
        if week_pnl_pct < -dd.weekly_pct:
            return GateDecision(False, f"weekly_dd {week_pnl_pct:.1f}%")
        if total_dd_pct < -dd.total_pct:
            return GateDecision(False, f"total_dd {total_dd_pct:.1f}%")
        return GateDecision(True, None)

    def check_volatility(self, current_vol: float, median_vol: float) -> GateDecision:
        if median_vol == 0:
            return GateDecision(True, None)
        mult = current_vol / median_vol
        vol = self.cfg.risk.volatility
        if mult > vol.hard_multiple:
            return GateDecision(False, f"vol_{mult:.1f}x")
        if mult > vol.soft_multiple:
            return GateDecision(True, f"vol_soft_{mult:.1f}x", size_multiplier=0.5)
        return GateDecision(True, None)

    def check_correlation(self, state, symbol: str, correlation_lookup) -> float:
        """Возвращает correlation penalty [0, 1]."""
        if not state.positions:
            return 0.0
        threshold = self.cfg.risk.correlation.threshold
        penalty   = 0.0
        for other_symbol in state.positions.keys():
            if other_symbol == symbol:
                continue
            corr = correlation_lookup(symbol, other_symbol)
            if corr is None:
                continue
            if abs(corr) > threshold:
                penalty += self.cfg.risk.correlation.reduction_factor * abs(corr)
        return min(penalty, 1.0)

    def check_position_cap(self, state, new_notional: float) -> GateDecision:
        equity = state.current_equity_usd()
        existing = state.total_notional_usd()
        total_after = existing + new_notional
        if total_after > equity * self.cfg.risk.max_notional_pct / 100:
            return GateDecision(False, "max_notional")
        if new_notional > equity * self.cfg.risk.per_position_cap_pct / 100:
            return GateDecision(False, "per_position_cap")
        if len(state.positions) >= self.cfg.risk.max_concurrent:
            return GateDecision(False, "max_concurrent")
        return GateDecision(True, None)
