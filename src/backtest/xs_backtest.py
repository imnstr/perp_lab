"""Backtest of the cross-sectional factor book on the venue's own history.

    python -m scripts.fetch_xs_history candles
    python -m scripts.fetch_xs_history funding --days 240 --top 60
    python -m src.backtest.xs_backtest                    # full table
    python -m src.backtest.xs_backtest --from 2025-01-01 --json out.json

What it reports, per pre-registered book (src/strategy/xs_core.py):
  gross / funding / cost / net per year at gross exposure 1.0, volatility,
  Sharpe with its standard error, max drawdown, turnover, weekly statistics,
  the same with every decision delayed one day, beta to BTC, and a per-year
  split. Delisted coins are in the data, the universe is chosen point-in-time.

What it cannot do: prove a Sharpe-1 strategy. The standard error of an
annualised Sharpe is about 1/sqrt(years); read the `±` column before the
point estimate.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from ..strategy.xs_core import (
    XsParams, combine, rank_weights, run_tranches, signal_carry, signal_momentum,
    signal_reversal, summarize, universe_mask,
)

# (label, rebalance every N days, fee bps, spread multiplier). Fixed before the
# full funding history was looked at; "maker" is a bound, not a forecast.
VARIANTS = (
    ("daily  taker", 1, 4.5, 1.0),
    ("weekly taker", 7, 4.5, 1.0),
    ("weekly maker", 7, 1.5, 0.0),
)

DATA = Path("data/xs")


def load_panels(data_dir: Path = DATA):
    c = pd.read_parquet(data_dir / "candles_1d.parquet")
    c["day"] = pd.to_datetime(c["t"], unit="ms", utc=True).dt.floor("D")
    c["usd"] = c["c"] * c["v"]
    close = c.pivot(index="day", columns="coin", values="c").sort_index()
    usd = c.pivot(index="day", columns="coin", values="usd").sort_index()
    # the last row is the still-open daily bar: not a close
    close, usd = close.iloc[:-1], usd.iloc[:-1]
    funding = None
    fpath = data_dir / "funding_1h.parquet"
    if fpath.exists():
        f = pd.read_parquet(fpath)
        f["day"] = pd.to_datetime(f["t"], unit="ms", utc=True).dt.floor("D")
        g = f.groupby(["day", "coin"])["rate"].agg(["sum", "count"]).reset_index()
        g = g[g["count"] >= 20]                         # incomplete days are not a daily figure
        funding = g.pivot(index="day", columns="coin", values="sum").reindex(close.index)
    return close, usd, funding


def books(close, usd, funding, p: XsParams) -> dict[str, pd.DataFrame]:
    """name → weights panel. One setting each; nothing here is tuned."""
    mask = universe_mask(close, usd, p)
    mom = signal_momentum(close, p)
    rev = signal_reversal(close, p)
    out = {
        "momentum_21d": rank_weights(mom, mask, p),
        "reversal_1d": rank_weights(rev, mask, p),
    }
    if funding is not None:
        fmask = mask & funding.notna()
        car = signal_carry(funding, p)
        out["carry_3d"] = rank_weights(car, fmask, p)
        out["carry+momentum"] = rank_weights(combine(car, mom, mask=fmask), fmask, p)
    return out


def _fmt(s: dict, keys) -> str:
    return " ".join(f"{s.get(k, float('nan')):>8}" for k in keys)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--data", default=str(DATA))
    ap.add_argument("--from", dest="start", default="2023-07-01")
    ap.add_argument("--to", dest="end", default=None)
    ap.add_argument("--json", default=None)
    ap.add_argument("--top-n", type=int, default=None, help="override XsParams.top_n (exploratory)")
    ap.add_argument("--min-liq", type=float, default=None, help="override min_liq_usd (exploratory)")
    args = ap.parse_args()

    p = XsParams()
    over = {}
    if args.top_n:
        over["top_n"] = args.top_n
    if args.min_liq:
        over["min_liq_usd"] = args.min_liq
    if over:
        p = XsParams(**{**p.__dict__, **over})
        print(f"overrides {over} — exploratory, not the pre-registered spec")

    close, usd, funding = load_panels(Path(args.data))
    liq = usd.rolling(p.liq_window_days, min_periods=p.liq_window_days // 2).median()
    mask = universe_mask(close, usd, p)
    start = pd.Timestamp(args.start, tz="UTC")
    end = pd.Timestamp(args.end, tz="UTC") if args.end else close.index[-1]
    sel = (close.index >= start) & (close.index <= end)

    n_names = mask.sum(axis=1)[sel]
    print(f"panel: {close.shape[1]} coins, {close.index[0].date()} → {close.index[-1].date()}; "
          f"window {start.date()} → {end.date()}")
    print(f"tradable names per day (liq >= ${p.min_liq_usd / 1e6:g}M, top {p.top_n}): "
          f"median {int(n_names.median())}, min {int(n_names.min())}, max {int(n_names.max())}; "
          f"days with a book: {(n_names >= p.min_names).sum()} of {len(n_names)}")
    if funding is not None:
        fd = funding.notna().any(axis=1)
        if fd.any():
            print(f"funding history: {funding.notna().any(axis=0).sum()} coins, "
                  f"{funding.index[fd][0].date()} → {funding.index[fd][-1].date()}")
    btc = close["BTC"].pct_change(fill_method=None).shift(-1) if "BTC" in close else None

    keys = ("ann_gross_pct", "ann_funding_pct", "ann_cost_pct", "ann_net_pct", "ann_vol_pct",
            "sharpe", "sharpe_se", "max_dd_pct", "turnover_per_day", "week_mean_pct",
            "weeks_negative_pct", "worst_week_pct")
    hdr = ("gross%/y", "fund%/y", "cost%/y", "net%/y", "vol%/y", "Sharpe", "±SE", "maxDD%",
           "turn/d", "wk mean%", "wk neg%", "worst wk%")
    print("\nPer unit of gross exposure (long + short legs sum to 1.0). Every weight change pays "
          "fee + spread.\n'weekly' = seven overlapping tranches; 'maker' = 1.5 bps and no spread, "
          "assumes every resting order fills.")
    print(f"{'book':15} {'execution':12} {'lag':>3} {'years':>5} "
          + " ".join(f"{h:>8}" for h in hdr) + "  beta_BTC")
    report: dict = {}
    for name, w in books(close, usd, funding, p).items():
        for label, every, fee, spread in VARIANTS:
            for lag in (0, 1):
                d = run_tranches(w, close, funding, liq, every, lag_days=lag,
                                 fee_bps=fee, spread_mult=spread)[sel]
                if name.startswith("carry") and funding is not None:
                    have = funding.notna().any(axis=1).reindex(d.index).fillna(False)
                    d = d[have.values]
                s = summarize(d)
                if "sharpe" not in s:
                    print(f"{name:15} {label:12} {lag:>3}   not enough days ({s.get('days', 0)})")
                    continue
                beta = float("nan")
                if btc is not None:
                    x = btc.reindex(d.index)
                    ok = x.notna() & (d["names"] > 0)
                    if ok.sum() > 30 and x[ok].var() > 0:
                        beta = float(np.cov(d["net"][ok], x[ok])[0, 1] / x[ok].var())
                print(f"{name:15} {label:12} {lag:>3} {s['years']:>5} " + _fmt(s, keys)
                      + f"  {beta:+.2f}")
                report[f"{name}|{label}|lag{lag}"] = {**s, "beta_btc": round(beta, 3)}
                if lag == 0 and every == 7 and spread == 1.0:
                    parts = []
                    for y, g in d.groupby(d.index.year):
                        sy = summarize(g)
                        if "sharpe" in sy:
                            parts.append(f"{y}: net {sy['ann_net_pct']:+.0f}%/y SR {sy['sharpe']:+.1f}")
                    if parts:
                        print(f"{'':32}by year → " + " | ".join(parts))
        print()

    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=1))
        print(f"\nwrote {args.json}")


if __name__ == "__main__":
    main()
