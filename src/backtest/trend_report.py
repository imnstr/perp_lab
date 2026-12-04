"""Report on the trend paper book: what it did, what the backtest said to
expect over the same number of weeks, and the stop rules.

    python -m src.backtest.trend_report --db db/perp_lab_scalp.db
    python -m src.backtest.trend_report --db db/perp_lab_scalp.db --verify

--verify fetches daily candles (public endpoint, ~8 small requests) and replays
the rule over the days the book has been running. The paper book and the
replay run the same code, so a gap beyond trading a few minutes after the close
means a bug, not bad luck.

Expectations come from the 2021-2026 backtest of the same rule
(src/backtest/trend_backtest.py), scaled by slot_vol. They are wide on purpose:
a rule with a Sharpe near 1 cannot be judged in weeks. The stop rules are
therefore about damage and correctness, not about proving the edge.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
import urllib.request

import numpy as np
import pandas as pd

from ..config.loader import load_config
from ..strategy.trend_core import TrendParams, run_trend

# Backtest of this rule, per unit of slot_vol (see STRATEGY_V3.md §4):
EXP_ANNUAL_NET_FULL   = 0.85   # 2021-2026 mean:  +42%/y at slot_vol 0.5 (8 symbols; 3 majors +48%)
EXP_ANNUAL_NET_RECENT = 0.47   # 2024-2026 mean:  +24%/y at slot_vol 0.5 (3 majors +23%)
EXP_ANNUAL_VOL        = 0.73   # 36%/y at slot_vol 0.5 (3 majors 42%)
WORST_DRAWDOWN        = 0.90   # backtest worst -34% (8 symbols) / -45% (3 majors) → stop at 0.9 x slot_vol


def _candles(endpoint: str, coin: str, start_ms: int, end_ms: int) -> dict[int, float]:
    body = json.dumps({"type": "candleSnapshot", "req": {
        "coin": coin, "interval": "1d", "startTime": start_ms, "endTime": end_ms}}).encode()
    req = urllib.request.Request(endpoint.rstrip("/") + "/info", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return {int(c["t"]): float(c["c"]) for c in json.load(r)}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--db", default="db/perp_lab_scalp.db")
    ap.add_argument("--config", default="config/scalp.yaml")
    ap.add_argument("--verify", action="store_true", help="replay the rule on venue candles")
    args = ap.parse_args()

    cfg = load_config(args.config)
    tb = cfg.trend_book
    p = TrendParams(lookback_days=tb.lookback_days, vol_days=tb.vol_days, slot_vol=tb.slot_vol,
                    max_slot_leverage=tb.max_slot_leverage, band=tb.band)
    coins = [c for c in (tb.coins or cfg.symbols) if c in cfg.symbols]

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    try:
        eq = pd.read_sql_query("SELECT * FROM trend_equity ORDER BY ts", con)
        tr = pd.read_sql_query("SELECT * FROM trend_trades ORDER BY ts", con)
        st = con.execute("SELECT v FROM trend_state WHERE k='book'").fetchone()
    except Exception as e:
        raise SystemExit(f"cannot read trend tables from {args.db}: {e}\n"
                         f"(has the trader run with trend_book.enabled: true?)")
    finally:
        con.close()
    if eq.empty:
        raise SystemExit("no equity snapshots yet — the book writes one per hour")
    state = json.loads(st[0]) if st else {}
    start_eq = float(state.get("start_equity", tb.equity_usd))

    days = (eq["ts"].iloc[-1] - eq["ts"].iloc[0]) / 86_400.0
    weeks = days / 7.0
    last = float(eq["equity"].iloc[-1])
    total = last / start_eq - 1.0
    peak = max(start_eq, float(eq["equity"].max()))
    dd_now = last / peak - 1.0
    run_peak = np.maximum.accumulate(np.maximum(eq["equity"].to_numpy(), start_eq))
    dd_max = float((eq["equity"].to_numpy() / run_peak - 1.0).min())
    daily = eq.assign(day=eq["ts"] // 86_400).groupby("day")["equity"].last()
    dret = daily.pct_change().dropna()
    vol = float(dret.std() * math.sqrt(365)) if len(dret) >= 5 else float("nan")
    wk = eq.assign(w=(eq["ts"] - eq["ts"].iloc[0]) // (7 * 86_400)).groupby("w")["equity"].last()
    wret = pd.concat([pd.Series([start_eq]), wk]).pct_change().dropna()

    print(f"trend paper book — {coins}, slot_vol {p.slot_vol:.0%}, {days:.1f} days "
          f"({weeks:.1f} weeks), {len(tr)} trades")
    print(f"  equity ${last:,.2f} from ${start_eq:,.2f}: {total * 100:+.2f}%   "
          f"fees ${float(eq['fees'].iloc[-1]):.2f}   funding ${float(eq['funding'].iloc[-1]):+.2f}   "
          f"gross now {float(eq['gross'].iloc[-1]) / last:.2f}x")
    print(f"  drawdown now {dd_now * 100:.1f}%, worst {dd_max * 100:.1f}%   "
          f"realised vol {vol * 100:.0f}%/y" if vol == vol else
          f"  drawdown now {dd_now * 100:.1f}%, worst {dd_max * 100:.1f}%")
    if len(wret):
        print("  weeks: " + " ".join(f"{x * 100:+.1f}%" for x in wret.tail(12)))

    if weeks < 2.0:
        print("\nless than two weeks of history: nothing to compare with the backtest yet")
    else:
        mu_lo = EXP_ANNUAL_NET_RECENT * p.slot_vol * weeks / 52.0
        mu_hi = EXP_ANNUAL_NET_FULL * p.slot_vol * weeks / 52.0
        sd = EXP_ANNUAL_VOL * p.slot_vol * math.sqrt(weeks / 52.0)
        print(f"\nbacktest expectation for {weeks:.1f} weeks at this risk: "
              f"{mu_lo * 100:+.1f}% to {mu_hi * 100:+.1f}%, give or take {2 * sd * 100:.0f}% (2 sd)")
        z = (total - (mu_lo + mu_hi) / 2) / sd
        print(f"  the book is {z:+.1f} sd from that. Inside ±2 sd says nothing either way; "
              f"it takes years, not weeks, to tell a Sharpe of 1 from 0.")

    print("\nstop rules")
    limit = -WORST_DRAWDOWN * p.slot_vol
    print(f"  T1 damage       {'KILL' if dd_now <= limit else 'ok':5} drawdown {dd_now * 100:.1f}% "
          f"vs limit {limit * 100:.0f}% (worse than anything in the 6-year backtest)")
    if days >= 364:
        y = eq[eq["ts"] >= eq["ts"].iloc[-1] - 365 * 86_400]
        yr = last / float(y["equity"].iloc[0]) - 1.0
        print(f"  T2 a losing year {'KILL' if yr < 0 else 'ok':5} last 365 days {yr * 100:+.1f}% "
              f"(the rule made money in each calendar year 2021-2026)")
    else:
        print(f"  T2 a losing year  n/a   needs 365 days, has {days:.0f}")

    if args.verify:
        first_day_ms = int(tr["ts"].iloc[0] // 86_400) * 86_400_000 - 86_400_000 if len(tr) else None
        if first_day_ms is None:
            print("  T3 replay         n/a   no trades yet")
            return
        end_ms = int(time.time() * 1000) + 2 * 86_400_000
        start_ms = first_day_ms - (p.lookback_days + p.vol_days + 10) * 86_400_000
        panel = pd.DataFrame({c: _candles(cfg.exchange.endpoint, c, start_ms, end_ms)
                              for c in coins}).sort_index().iloc[:-1]      # drop the forming bar
        idx = int(np.searchsorted(panel.index.to_numpy(), first_day_ms))
        sim = run_trend(panel, None, p, fee_bps=tb.fee_bps, start=idx)
        replay = float((1 + sim["net"].iloc[idx:]).prod() - 1.0)
        # the paper equity also carries today's unfinished bar and funding;
        # compare price P&L up to the last completed bar
        paper_px = total - float(eq["funding"].iloc[-1]) / start_eq
        tol = 0.01 + 0.15 * abs(replay)
        gap = paper_px - replay
        print(f"  T3 replay        {'ok' if abs(gap) <= tol else 'CHECK':5} paper ex-funding "
              f"{paper_px * 100:+.2f}% vs rule replayed on venue closes {replay * 100:+.2f}% "
              f"(gap {gap * 100:+.2f}%, tolerance {tol * 100:.1f}%; the paper book also holds "
              f"today's open bar)")


if __name__ == "__main__":
    main()
