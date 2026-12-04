"""Cross-sectional factor book — the pure part.

Everything here is a function of a daily panel (closes, dollar volume, daily
funding) and is shared by the backtest (src/backtest/xs_backtest.py) and the
paper book (src/strategy/xs_book.py), so what is simulated is what would run.

Conventions
  * panels are pandas DataFrames indexed by day (UTC bar open, ms or datetime),
    one column per coin, NaN where the coin did not trade;
  * a row `t` holds information available at the CLOSE of day `t`;
  * weights decided at the close of `t` earn the return of day `t+1`;
  * funding is the sum of the 24 hourly rates of the day, as a fraction
    (+ = longs pay shorts).

The specification below was fixed before any backtest was run and has one
setting per signal. It is deliberately plain: three textbook premia, rank
weights, no fitted parameters.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

TAKER_FEE_BPS = 4.5


@dataclass(frozen=True)
class XsParams:
    min_history_days: int   = 45       # listed at least this long
    liq_window_days:  int   = 30       # liquidity = median daily USD volume over this window
    min_liq_usd:      float = 2_000_000.0
    top_n:            int   = 40       # most liquid coins that pass the floor
    min_names:        int   = 12       # fewer tradable names than this → stay flat
    max_weight:       float = 0.10     # per name, as a share of gross
    carry_days:       int   = 3        # funding averaged over the last N days
    mom_days:         int   = 21       # return over N days ...
    mom_skip:         int   = 1        # ... ending this many days ago
    rev_days:         int   = 1        # last N days' return, sign flipped


def universe_mask(close: pd.DataFrame, usd_vol: pd.DataFrame, p: XsParams) -> pd.DataFrame:
    """Point-in-time tradable set: boolean panel, True where the coin may be
    held at the close of that day. Uses nothing later than the row itself."""
    age = close.notna().cumsum()
    liq = usd_vol.rolling(p.liq_window_days, min_periods=p.liq_window_days // 2).median()
    ok = (age >= p.min_history_days) & (liq >= p.min_liq_usd) & close.notna()
    rank = liq.where(ok).rank(axis=1, ascending=False, method="first")
    mask = ok & (rank <= p.top_n)
    enough = mask.sum(axis=1) >= p.min_names
    return mask.where(enough, False).astype(bool)


def signal_carry(funding_daily: pd.DataFrame, p: XsParams) -> pd.DataFrame:
    """High score = recently NEGATIVE funding = being long gets paid."""
    return -funding_daily.rolling(p.carry_days, min_periods=p.carry_days).mean()


def signal_momentum(close: pd.DataFrame, p: XsParams) -> pd.DataFrame:
    lagged = close.shift(p.mom_skip)
    return np.log(lagged / lagged.shift(p.mom_days))


def signal_reversal(close: pd.DataFrame, p: XsParams) -> pd.DataFrame:
    return -np.log(close / close.shift(p.rev_days))


def rank_weights(score: pd.DataFrame, mask: pd.DataFrame, p: XsParams) -> pd.DataFrame:
    """Dollar-neutral rank weights with gross exposure 1.0 per row.
    w_i ∝ rank_i − mean rank over the tradable names with a score; capped per
    name; rows without enough names are all zero."""
    s = score.where(mask)
    n = s.notna().sum(axis=1)
    r = s.rank(axis=1, method="average")
    centered = r.sub((n + 1) / 2.0, axis=0)
    gross = centered.abs().sum(axis=1).replace(0.0, np.nan)
    w = centered.div(gross, axis=0)
    w = w.clip(lower=-p.max_weight, upper=p.max_weight)
    # re-centre and re-scale after the cap (one pass is enough at top_n >= 12)
    w = w.sub(w.mean(axis=1), axis=0)
    gross = w.abs().sum(axis=1).replace(0.0, np.nan)
    w = w.div(gross, axis=0)
    w = w.where(n >= p.min_names, 0.0)
    return w.fillna(0.0)


def combine(*scores: pd.DataFrame, mask: pd.DataFrame) -> pd.DataFrame:
    """Equal-weight average of cross-sectional z-scores (winsorised at ±2.5)."""
    zs = []
    for s in scores:
        x = s.where(mask)
        z = x.sub(x.mean(axis=1), axis=0).div(x.std(axis=1).replace(0.0, np.nan), axis=0)
        zs.append(z.clip(-2.5, 2.5))
    return sum(zs) / len(zs)


def half_spread_bps(liq_usd: pd.DataFrame) -> pd.DataFrame:
    """One-way spread cost by liquidity tier. Calibrated on the venue's impact
    prices observed 2026-12-04 (full impact spread: majors 0.1–0.6 bps, $10–100M
    names 3–12 bps, $2–5M names 8–40 bps); deliberately on the high side."""
    out = pd.DataFrame(8.0, index=liq_usd.index, columns=liq_usd.columns)
    out = out.mask(liq_usd >= 5_000_000, 5.0)
    out = out.mask(liq_usd >= 20_000_000, 2.5)
    out = out.mask(liq_usd >= 200_000_000, 0.5)
    return out


@dataclass
class BookResult:
    daily: pd.DataFrame        # gross, funding, cost, net, turnover — per unit of gross exposure
    weights: pd.DataFrame


def run_book(weights: pd.DataFrame, close: pd.DataFrame, funding_daily: pd.DataFrame | None,
             liq_usd: pd.DataFrame, lag_days: int = 0, rebalance_every: int = 1,
             fee_bps: float = TAKER_FEE_BPS, spread_mult: float = 1.0,
             offset: int = 0) -> BookResult:
    """P&L of following `weights` (decided at each close) through the next day.

    lag_days         delays every decision by N days. The gap between lag 0 and
                     lag 1 shows how much of a result depends on trading exactly
                     at the close the signal was computed on.
    rebalance_every  trade to target only every N-th day; in between positions
                     are left alone and drift with prices (no cost). `offset`
                     picks which day of the cycle; `run_tranches` averages over
                     all of them so a result does not hinge on the start date.
    fee_bps / spread_mult
                     cost of every change in a weight: fee + spread_mult x half
                     spread of the coin's liquidity tier. Defaults = taker.
                     (1.5, 0.0) is the resting-order bound: maker fee, no spread
                     paid — optimistic, it assumes every order fills."""
    target = weights.shift(lag_days).fillna(0.0)
    cols = target.columns
    ret = close.reindex(columns=cols).pct_change(fill_method=None).fillna(0.0).to_numpy()
    tgt = target.to_numpy()
    n_days, n_coins = tgt.shape
    cost_bps = (fee_bps + spread_mult * half_spread_bps(liq_usd).reindex(
        index=target.index, columns=cols)).fillna(fee_bps + spread_mult * 8.0).to_numpy()
    fund = (funding_daily.reindex(index=target.index, columns=cols).fillna(0.0).to_numpy()
            if funding_daily is not None else np.zeros_like(tgt))

    held = np.zeros((n_days, n_coins))
    turnover = np.zeros(n_days)
    cost = np.zeros(n_days)
    prev = np.zeros(n_coins)
    for t in range(n_days):
        drift = prev * (1.0 + ret[t])              # yesterday's book after today's move
        if (t - offset) % rebalance_every == 0 and t >= offset:
            w = tgt[t]
            trade = np.abs(w - drift)
            turnover[t] = trade.sum()
            cost[t] = (trade * cost_bps[t]).sum() / 10_000.0
        else:
            w = drift
        held[t] = w
        prev = w
    # the book held at the close of t earns day t+1 (a coin whose price vanishes
    # — delisting — is marked flat; the exit is charged at the next rebalance)
    gross = np.zeros(n_days)
    fpnl = np.zeros(n_days)
    gross[:-1] = (held[:-1] * ret[1:]).sum(axis=1)
    fpnl[:-1] = -(held[:-1] * fund[1:]).sum(axis=1)
    daily = pd.DataFrame({
        "gross": gross, "funding": fpnl, "cost": -cost,
        "net": gross + fpnl - cost, "turnover": turnover,
        "names": (held != 0).sum(axis=1),
    }, index=target.index)
    return BookResult(daily=daily, weights=pd.DataFrame(held, index=target.index, columns=cols))


def run_tranches(weights: pd.DataFrame, close: pd.DataFrame,
                 funding_daily: pd.DataFrame | None, liq_usd: pd.DataFrame,
                 rebalance_every: int, **kw) -> pd.DataFrame:
    """Average of `rebalance_every` books, each rebalanced on a different day of
    the cycle (overlapping tranches, total gross 1.0). Same expected return as a
    single N-day book, without the luck of which weekday it started on."""
    if rebalance_every <= 1:
        return run_book(weights, close, funding_daily, liq_usd, rebalance_every=1, **kw).daily
    parts = [run_book(weights, close, funding_daily, liq_usd,
                      rebalance_every=rebalance_every, offset=k, **kw).daily
             for k in range(rebalance_every)]
    out = sum(parts) / len(parts)
    out["names"] = np.maximum.reduce([p["names"].to_numpy() for p in parts])
    return out


def summarize(daily: pd.DataFrame, periods_per_year: float = 365.0) -> dict:
    d = daily[daily["names"] > 0]
    if len(d) < 30:
        return {"days": int(len(d))}
    net = d["net"]
    years = len(d) / periods_per_year
    mu, sd = net.mean(), net.std()
    sharpe = mu / sd * np.sqrt(periods_per_year) if sd > 0 else float("nan")
    eq = (1.0 + net).cumprod()
    dd = (eq / eq.cummax() - 1.0).min()
    weekly = (1.0 + net).groupby(np.arange(len(net)) // 7).prod() - 1.0
    return {
        "days": int(len(d)), "years": round(years, 2),
        "ann_gross_pct": round(d["gross"].mean() * periods_per_year * 100, 1),
        "ann_funding_pct": round(d["funding"].mean() * periods_per_year * 100, 1),
        "ann_cost_pct": round(d["cost"].mean() * periods_per_year * 100, 1),
        "ann_net_pct": round(mu * periods_per_year * 100, 1),
        "ann_vol_pct": round(sd * np.sqrt(periods_per_year) * 100, 1),
        "sharpe": round(float(sharpe), 2),
        # standard error of an annualised Sharpe ratio ≈ sqrt((1 + SR²/2) / years)
        "sharpe_se": round(float(np.sqrt((1 + 0.5 * sharpe ** 2) / years)), 2),
        "max_dd_pct": round(float(dd) * 100, 1),
        "turnover_per_day": round(float(d["turnover"].mean()), 3),
        "week_mean_pct": round(float(weekly.mean()) * 100, 2),
        "week_median_pct": round(float(weekly.median()) * 100, 2),
        "weeks_negative_pct": round(float((weekly < 0).mean()) * 100, 0),
        "worst_week_pct": round(float(weekly.min()) * 100, 1),
    }
