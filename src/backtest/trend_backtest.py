"""Backtest of the trend book (src/strategy/trend_core.py) on daily history.

    python -m scripts.fetch_xs_history candles
    python -m scripts.fetch_xs_history funding --days 1320 --coins BTC,ETH,SOL,HYPE
    python -m src.backtest.trend_backtest
    python -m src.backtest.trend_backtest --coins BTC,ETH,SOL,HYPE --slot-vol 0.5

Prints, for the rule exactly as the paper book runs it: net return, volatility,
Sharpe with its standard error, drawdown, weekly statistics, a per-year split,
the same with decisions delayed a day, and three funding assumptions for the
years the venue has no funding record for. Then what the numbers mean for a
$1,000 account.

Read the ± column first. Six years put about ±0.5 on a Sharpe ratio; this can
show that a rule was not a disaster, not that it will keep working.
"""
from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

from ..strategy.trend_core import TrendParams, run_trend
from ..strategy.xs_core import summarize
from .xs_backtest import DATA, load_panels

KEYS = ("ann_net_pct", "ann_gross_pct", "ann_funding_pct", "ann_cost_pct", "ann_vol_pct",
        "sharpe", "sharpe_se", "max_dd_pct", "week_mean_pct", "week_median_pct",
        "weeks_negative_pct", "worst_week_pct", "turnover_per_day")
HDR = ("net%/y", "gross%/y", "fund%/y", "cost%/y", "vol%/y", "Sharpe", "±SE", "maxDD%",
       "wk mean%", "wk med%", "wk neg%", "worst wk%", "turn/d")


def _row(label: str, s: dict) -> str:
    return f"{label:34} {s.get('years', 0):>5} " + " ".join(f"{s.get(k, float('nan')):>9}" for k in KEYS)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--data", default=str(DATA))
    ap.add_argument("--coins", default="BTC,ETH,SOL")
    ap.add_argument("--from", dest="start", default="2021-01-01")
    ap.add_argument("--slot-vol", type=float, default=None, help="override TrendParams.slot_vol")
    ap.add_argument("--fee-bps", type=float, default=5.0)
    ap.add_argument("--json", default=None)
    args = ap.parse_args()

    close, _, funding = load_panels(Path(args.data))
    coins = [c for c in args.coins.split(",") if c in close.columns]
    px = close[coins]
    fund = funding[coins] if funding is not None else None
    start = pd.Timestamp(args.start, tz="UTC")
    p = TrendParams() if args.slot_vol is None else replace(TrendParams(), slot_vol=args.slot_vol)

    have_f = fund.notna().any(axis=1) if fund is not None else pd.Series(False, index=px.index)
    f_from = have_f[have_f].index[0].date() if have_f.any() else None
    print(f"coins {coins}; prices {px.dropna(how='all').index[0].date()} → {px.index[-1].date()}; "
          f"recorded funding from {f_from}")
    print(f"rule: sign of {p.lookback_days}d return, each slot sized to {p.slot_vol:.0%} annual vol "
          f"(cap {p.max_slot_leverage}x), band {p.band:.0%}, cost {args.fee_bps:g} bps one-way\n")
    print(f"{'variant':34} {'years':>5} " + " ".join(f"{h:>9}" for h in HDR))

    report: dict = {}

    def run(label: str, params: TrendParams, lag: int, assumed, since=start, by_year=False,
            fee=args.fee_bps):
        d = run_trend(px, fund, params, fee_bps=fee, lag_days=lag,
                      assumed_funding_apr=assumed)
        d = d[d.index >= since]
        s = summarize(d)
        print(_row(label, s))
        report[label] = s
        if by_year:
            parts = []
            for y, g in d.groupby(d.index.year):
                sy = summarize(g)
                if "sharpe" in sy:
                    parts.append(f"{y}: {sy['ann_net_pct']:+.0f}%/y SR {sy['sharpe']:+.1f} "
                                 f"DD {sy['max_dd_pct']:.0f}%")
            print(f"{'':6}by year → " + " | ".join(parts))
        return d, s

    # Funding before the venue's record: longs pay / shorts receive an assumed
    # flat rate. 11% is the venue's baseline; 25% is a hot-market stress.
    d_main, s_main = run("as run (assumed funding 11% APR)", p, 0, 0.11, by_year=True)
    run("decisions one day late", p, 1, 0.11)
    run("no funding before the record", p, 0, None)
    run("assumed funding 25% APR", p, 0, 0.25)
    run("no band (trade every day)", replace(p, band=0.0), 0, 0.11)
    run(f"cost doubled ({2 * args.fee_bps:g} bps one-way)", p, 0, 0.11, fee=2 * args.fee_bps)
    if f_from is not None:
        run("only days with recorded funding", p, 0, None, since=pd.Timestamp(f_from, tz="UTC"))

    # always-long reference with the same sizing: how much is trend, how much is beta
    ret = px.pct_change(fill_method=None)
    vol = ret.rolling(p.vol_days, min_periods=p.min_vol_obs).std() * np.sqrt(365.0)
    size = (p.slot_vol / vol).clip(upper=p.max_slot_leverage)
    w = size.div(size.notna().sum(axis=1).replace(0, np.nan), axis=0)
    bh = (w * ret.shift(-1)).sum(axis=1) - (w * 0.11 / 365.0).sum(axis=1)
    bh = bh[bh.index >= start]
    eq = (1 + bh).cumprod()
    print(f"\nreference, always long with the same sizing: {bh.mean() * 365 * 100:+.1f}%/y, "
          f"vol {bh.std() * np.sqrt(365) * 100:.1f}%, Sharpe {bh.mean() / bh.std() * np.sqrt(365):.2f}, "
          f"max drawdown {(eq / eq.cummax() - 1).min() * 100:.0f}%")
    corr = float(np.corrcoef(d_main["net"].reindex(bh.index).fillna(0), bh)[0, 1])
    print(f"correlation of the trend book with that reference: {corr:+.2f}")

    wk = (1.0 + d_main["net"]).groupby(np.arange(len(d_main)) // 7).prod() - 1.0
    q = wk.quantile([0.05, 0.25, 0.5, 0.75, 0.95]) * 100
    print(f"\nOn $1,000 at these settings: mean week {wk.mean() * 1000:+.1f} USD, "
          f"median {wk.median() * 1000:+.1f}; 5% / 25% / 75% / 95% of weeks: "
          f"{q[0.05] * 10:+.0f} / {q[0.25] * 10:+.0f} / {q[0.75] * 10:+.0f} / {q[0.95] * 10:+.0f} USD; "
          f"weeks at +10% or better: {(wk >= 0.10).mean() * 100:.1f}%")
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
