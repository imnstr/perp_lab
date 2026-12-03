from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field


@dataclass
class TradeRecord:
    symbol:   str
    side:     str
    entry_price: float
    exit_price:  float
    size_contracts: float
    notional_entry: float
    realized_pnl:   float
    opened_ts: float
    closed_ts: float
    holding_s: float

    @property
    def return_pct(self) -> float:
        if self.notional_entry == 0:
            return 0.0
        return self.realized_pnl / self.notional_entry * 100


@dataclass
class EquityPoint:
    ts:     float
    equity: float


@dataclass
class Metrics:
    starting_equity: float
    final_equity:    float
    total_return_pct: float
    cagr:            float
    sharpe:          float
    sortino:         float
    max_drawdown_pct: float
    max_dd_duration_s: float
    calmar:          float
    win_rate:        float
    profit_factor:   float
    avg_win_usd:     float
    avg_loss_usd:    float
    avg_holding_s:   float
    num_trades:      int
    exposure_time_frac: float = 0.0


def compute(equity_curve: list[EquityPoint], trades: list[TradeRecord],
            starting_equity: float, annualization: int = 365) -> Metrics:
    if not equity_curve:
        return Metrics(starting_equity, starting_equity, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)

    final = equity_curve[-1].equity
    total_return = (final - starting_equity) / starting_equity * 100

    returns = []
    for i in range(1, len(equity_curve)):
        prev = equity_curve[i - 1].equity
        cur  = equity_curve[i].equity
        if prev > 0:
            returns.append((cur - prev) / prev)
    mean_ret = statistics.mean(returns) if returns else 0.0
    std_ret  = statistics.pstdev(returns) if len(returns) > 1 else 0.0
    downside = [r for r in returns if r < 0]
    down_std = statistics.pstdev(downside) if len(downside) > 1 else 0.0
    sharpe   = (mean_ret / std_ret) * math.sqrt(annualization) if std_ret > 0 else 0.0
    sortino  = (mean_ret / down_std) * math.sqrt(annualization) if down_std > 0 else 0.0

    # drawdown
    peak = equity_curve[0].equity
    peak_ts = equity_curve[0].ts
    max_dd = 0.0
    max_dd_duration = 0.0
    current_dd_start = peak_ts
    for p in equity_curve:
        if p.equity > peak:
            peak = p.equity
            peak_ts = p.ts
            current_dd_start = p.ts
        dd_pct = (p.equity - peak) / peak * 100 if peak > 0 else 0
        if dd_pct < max_dd:
            max_dd = dd_pct
            max_dd_duration = max(max_dd_duration, p.ts - current_dd_start)

    # CAGR / Calmar
    total_seconds = equity_curve[-1].ts - equity_curve[0].ts
    years = total_seconds / (365 * 86400) if total_seconds > 0 else 0
    cagr = ((final / starting_equity) ** (1 / years) - 1) * 100 if years > 0 and final > 0 else 0
    calmar = cagr / abs(max_dd) if max_dd < 0 else 0

    wins   = [t for t in trades if t.realized_pnl > 0]
    losses = [t for t in trades if t.realized_pnl < 0]
    win_rate = len(wins) / len(trades) * 100 if trades else 0
    gross_win  = sum(t.realized_pnl for t in wins)
    gross_loss = abs(sum(t.realized_pnl for t in losses))
    profit_factor = gross_win / gross_loss if gross_loss > 0 else (float("inf") if gross_win > 0 else 0)
    avg_win  = statistics.mean([t.realized_pnl for t in wins])    if wins   else 0
    avg_loss = statistics.mean([t.realized_pnl for t in losses]) if losses else 0
    avg_hold = statistics.mean([t.holding_s for t in trades])     if trades else 0

    return Metrics(
        starting_equity=starting_equity,
        final_equity=final,
        total_return_pct=total_return,
        cagr=cagr,
        sharpe=sharpe,
        sortino=sortino,
        max_drawdown_pct=max_dd,
        max_dd_duration_s=max_dd_duration,
        calmar=calmar,
        win_rate=win_rate,
        profit_factor=profit_factor,
        avg_win_usd=avg_win,
        avg_loss_usd=avg_loss,
        avg_holding_s=avg_hold,
        num_trades=len(trades),
    )
