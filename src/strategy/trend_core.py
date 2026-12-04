"""Time-series trend book on the liquid majors — the pure part.

Rule (one setting, written down before it was run on data):
    direction_i = sign(close_i / close_i[28 days ago] - 1)
    size_i      = min(slot_vol / realised_vol_30d_i, max_slot_leverage) / n_coins
    weight_i    = direction_i * size_i                 (fraction of equity, signed)

A position is touched only when its direction flips or its target moved by more
than `band` of itself. That is the whole strategy: follow the one-month trend,
size every coin to the same risk, do not churn.

Shared by the backtest (src/backtest/trend_backtest.py) and the paper book
(src/strategy/trend_book.py): the simulator below calls the same two functions
the live book calls once a day.

Conventions: daily panels indexed by day (UTC), one column per coin; row t is
known at the close of day t; a decision at the close of t earns day t+1;
funding is the sum of the day's hourly rates (+ = longs pay).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

ANN = 365.0


@dataclass(frozen=True)
class TrendParams:
    lookback_days:     int   = 28
    vol_days:          int   = 30
    slot_vol:          float = 0.50    # annual vol each coin slot is sized to (book vol ≈ 0.8 x this)
    max_slot_leverage: float = 1.5     # cap on slot_vol / realised vol
    band:              float = 0.25    # no trade while |target - held| <= band x |target|
    min_vol_obs:       int   = 20


def trend_targets(close: pd.DataFrame, p: TrendParams) -> pd.DataFrame:
    """Signed target weights (fraction of equity) for every day. Row t uses
    closes up to and including t only."""
    ret = close.pct_change(fill_method=None)
    vol = ret.rolling(p.vol_days, min_periods=p.min_vol_obs).std() * np.sqrt(ANN)
    direction = np.sign(close / close.shift(p.lookback_days) - 1.0)
    size = (p.slot_vol / vol).clip(upper=p.max_slot_leverage)
    raw = direction * size
    n = raw.notna().sum(axis=1).replace(0, np.nan)
    return raw.div(n, axis=0).fillna(0.0)


def apply_band(target: np.ndarray, held: np.ndarray, band: float) -> np.ndarray:
    """Positions after the daily decision, both as fractions of equity.
    Trade a coin to its target if the direction differs (including opening and
    closing) or the target moved out of the band; otherwise leave it alone."""
    flip = np.sign(target) != np.sign(held)
    far = np.abs(target - held) > band * np.abs(target)
    return np.where(flip | far, target, held)


def run_trend(close: pd.DataFrame, funding_daily: pd.DataFrame | None, p: TrendParams,
              fee_bps: float = 5.0, lag_days: int = 0, assumed_funding_apr: float | None = None,
              start: int = 0) -> pd.DataFrame:
    """Simulate the book with compounding equity. Returns a daily frame with
    gross / funding / cost / net (fractions of the day's starting equity),
    turnover and number of open names — same shape as xs_core.summarize expects.

    fee_bps               one-way cost of every trade (taker 4.5 + ~0.5 spread on majors)
    assumed_funding_apr   used on days without recorded funding: longs pay this
                          rate, shorts receive it. None = no funding on those days.
    start                 row index of the first decision; the book is flat before
                          it (to replay a paper book that began on a known day)."""
    cols = list(close.columns)
    targets = trend_targets(close, p).shift(lag_days).fillna(0.0).to_numpy().copy()
    targets[:start] = 0.0
    ret = close.pct_change(fill_method=None).fillna(0.0).to_numpy()
    n_days = len(close)
    if funding_daily is not None:
        f = funding_daily.reindex(index=close.index, columns=cols)
        fund = f.to_numpy(dtype=float)
    else:
        fund = np.full((n_days, len(cols)), np.nan)
    if assumed_funding_apr is not None:
        fund = np.where(np.isnan(fund), assumed_funding_apr / ANN, fund)
    fund = np.nan_to_num(fund, nan=0.0)

    equity = 1.0
    pos = np.zeros(len(cols))            # signed notional, in units of initial equity
    out = np.zeros((n_days, 6))
    for t in range(n_days):
        start = equity
        gross = float((pos * ret[t]).sum())             # day t's move on the book held into it
        fpnl = float(-(pos * fund[t]).sum())
        pos = pos * (1.0 + ret[t])
        equity += gross + fpnl
        if equity <= 0:                                  # wiped out: stay flat forever
            out[t] = (gross / start, fpnl / start, 0.0, -1.0, 0.0, 0)
            pos[:] = 0.0
            equity = 0.0
            break
        held_w = pos / equity
        new_w = apply_band(targets[t], held_w, p.band)
        trade = np.abs(new_w - held_w) * equity
        # size on the equity before the fee, then pay the fee — the order a real
        # (and the paper) account does it in
        pos = new_w * equity
        cost = float(trade.sum()) * fee_bps / 10_000.0
        equity -= cost
        out[t] = (gross / start, fpnl / start, -cost / start,
                  (gross + fpnl - cost) / start, trade.sum() / start,
                  int((new_w != 0).sum()))
    return pd.DataFrame(out, index=close.index,
                        columns=["gross", "funding", "cost", "net", "turnover", "names"])
