"""Cross-asset lead-lag через rolling β residual.

Fable fix: вместо correlation (SE 0.29 на 6 часах) — EW-covariance / EW-variance
на 5-min returns с 48h half-life. Residual от expected move + shrinkage.
"""
from __future__ import annotations

import math

from .base import BaseSignal, SignalValue


def _ew_cov_var(x: list[float], y: list[float], half_life_bars: float) -> tuple[float, float]:
    """Exponentially-weighted cov(x,y) и var(y). λ = 0.5 ** (1/half_life)."""
    if not x or len(x) != len(y):
        return 0.0, 0.0
    lam = 0.5 ** (1.0 / half_life_bars) if half_life_bars > 0 else 0.5
    # формируем веса: самый свежий наблюдаемый — максимальный вес
    w = [lam ** (len(x) - 1 - i) for i in range(len(x))]
    sw = sum(w)
    if sw == 0:
        return 0.0, 0.0
    mx = sum(w[i] * x[i] for i in range(len(x))) / sw
    my = sum(w[i] * y[i] for i in range(len(y))) / sw
    cov = sum(w[i] * (x[i] - mx) * (y[i] - my) for i in range(len(x))) / sw
    vy  = sum(w[i] * (y[i] - my) ** 2 for i in range(len(y))) / sw
    return cov, vy


class CorrelationBreak(BaseSignal):
    name = "corr_break"

    def __init__(self, leader: str = "BTC",
                 lookback_bars: int = 288,       # 24h на 5m
                 half_life_bars: float = 96,      # 8h half-life
                 move_window_bars: int = 3,
                 move_sigma_min: float = 1.5,
                 shrinkage: float = 0.3):         # 0.7 × β̂ + 0.3 × 1.0 (prior)
        self.leader = leader
        self.lookback_bars = lookback_bars
        self.half_life_bars = half_life_bars
        self.move_window_bars = move_window_bars
        self.move_sigma_min = move_sigma_min
        self.shrinkage = shrinkage

    async def compute(self, symbol: str, market_state) -> SignalValue:
        if symbol == self.leader:
            return SignalValue(self.name, 0.0, {"reason": "symbol_is_leader"})

        c_self = market_state.candles(symbol, "5m")
        c_lead = market_state.candles(self.leader, "5m")
        n = min(len(c_self), len(c_lead), self.lookback_bars + self.move_window_bars + 2)
        if n < 30:
            return SignalValue(self.name, 0.0, {"reason": "not_enough_5m"})

        self_c = [c.close for c in c_self[-n:]]
        lead_c = [c.close for c in c_lead[-n:]]

        def log_rets(arr):
            return [math.log(arr[i]/arr[i-1]) for i in range(1, len(arr)) if arr[i-1] > 0 and arr[i] > 0]

        r_self = log_rets(self_c)
        r_lead = log_rets(lead_c)
        m = min(len(r_self), len(r_lead))
        r_self, r_lead = r_self[-m:], r_lead[-m:]

        # оценка β на history, исключая последние move_window_bars (чтобы не leak)
        hist_self = r_self[:-self.move_window_bars]
        hist_lead = r_lead[:-self.move_window_bars]
        if len(hist_self) < 20:
            return SignalValue(self.name, 0.0, {"reason": "baseline_short"})

        cov, var_lead = _ew_cov_var(hist_self, hist_lead, self.half_life_bars)
        if var_lead <= 0:
            return SignalValue(self.name, 0.0, {"reason": "zero_var"})

        beta_raw = cov / var_lead
        beta = (1 - self.shrinkage) * beta_raw + self.shrinkage * 1.0  # shrink к 1.0

        # σ residuals на history
        resids_hist = [r_self[i] - beta * r_lead[i] for i in range(len(hist_self))]
        if len(resids_hist) < 10:
            return SignalValue(self.name, 0.0, {"reason": "resid_short"})
        import statistics
        sigma_resid = statistics.pstdev(resids_hist)
        if sigma_resid == 0:
            return SignalValue(self.name, 0.0, {"reason": "zero_resid_var"})

        # Последние move_window_bars: ожидаемое move follower = β × leader_move
        recent_lead = sum(r_lead[-self.move_window_bars:])
        recent_self = sum(r_self[-self.move_window_bars:])

        # σ 5m leader
        sigma_lead = statistics.pstdev(hist_lead) if len(hist_lead) > 2 else 0
        if sigma_lead == 0:
            return SignalValue(self.name, 0.0, {"reason": "zero_lead_sigma"})
        lead_z = recent_lead / (sigma_lead * math.sqrt(self.move_window_bars))
        if abs(lead_z) < self.move_sigma_min:
            return SignalValue(self.name, 0.0, {
                "beta": beta, "lead_z": lead_z, "reason": "leader_move_insufficient",
            })

        expected = beta * recent_lead
        gap = expected - recent_self
        gap_z = gap / (sigma_resid * math.sqrt(self.move_window_bars))

        meta = {"beta": beta, "beta_raw": beta_raw, "lead_z": lead_z,
                "recent_lead": recent_lead, "recent_self": recent_self,
                "expected": expected, "gap_z": gap_z}

        if abs(gap_z) < 0.6:
            return SignalValue(self.name, 0.0, meta | {"reason": "gap_small"})

        magnitude = min(abs(gap_z) / 2.5, 1.0)
        value = (0.4 + 0.5 * magnitude) * (1 if gap_z > 0 else -1)
        return SignalValue(self.name, value, meta)
