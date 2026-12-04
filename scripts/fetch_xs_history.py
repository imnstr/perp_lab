"""History for cross-sectional research: daily candles and hourly funding for
every perp the venue has ever listed (delisted ones included — leaving them
out would bias any long/short backtest toward survivors).

    python -m scripts.fetch_xs_history candles                      # ~12 min, all coins
    python -m scripts.fetch_xs_history funding --days 240 --top 60  # ~25 min
    python -m scripts.fetch_xs_history funding --days 900 --top 80 --budget 300   # overnight, next to the trader

Output (parquet, under data/xs/, gitignored):
    candles_1d.parquet   coin, t (ms, bar open), o, h, l, c, v (base units)
    funding_1h.parquet   coin, t (ms), rate (per hour), premium

Both commands are resumable: coins already on disk are extended, not refetched.
Weights follow the venue's rule (20 per call, +1 per 60 candles or per 20
funding rows returned) and the script paces itself to `--budget` weight per
minute out of the 1200 the IP has. Public endpoints, no keys.
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
from pathlib import Path

import pandas as pd

API = "https://api.hyperliquid.xyz/info"
OUT = Path("data/xs")
DAY_MS = 86_400_000


class Budget:
    """Sliding one-minute weight budget."""

    def __init__(self, per_min: float):
        self.per_min = per_min
        self.spent: list[tuple[float, float]] = []

    def wait(self, weight: float) -> None:
        while True:
            now = time.time()
            self.spent = [(t, w) for t, w in self.spent if now - t < 60.0]
            if sum(w for _, w in self.spent) + weight <= self.per_min:
                self.spent.append((now, weight))
                return
            time.sleep(0.5)

    def top_up(self, extra: float) -> None:
        if extra > 0:
            self.spent.append((time.time(), extra))


def post(body: dict, budget: Budget, base_weight: float = 20.0, retries: int = 5):
    budget.wait(base_weight)
    delay = 5.0
    for attempt in range(retries):
        try:
            req = urllib.request.Request(API, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                print(f"  429 — pausing {delay:.0f}s")
                time.sleep(delay)
                delay = min(delay * 2, 120.0)
                continue
            if e.code >= 500 and attempt < retries - 1:
                time.sleep(delay)
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == retries - 1:
                raise
            time.sleep(delay)
    raise RuntimeError("rate limited repeatedly; lower --budget")


def exchange_now_ms(budget: Budget) -> int:
    """The venue's clock, not the host's (a skewed host clock would silently
    truncate every request window)."""
    trades = post({"type": "recentTrades", "coin": "BTC"}, budget)
    return max(int(t["time"]) for t in trades)


def universe(budget: Budget) -> list[dict]:
    meta, ctxs = post({"type": "metaAndAssetCtxs"}, budget)
    out = []
    for u, c in zip(meta["universe"], ctxs):
        try:
            vol = float(c.get("dayNtlVlm") or 0.0)
        except (TypeError, ValueError):
            vol = 0.0
        out.append({"coin": u["name"], "delisted": bool(u.get("isDelisted")),
                    "max_leverage": u.get("maxLeverage"), "day_vol": vol})
    return out


def _load(path: Path) -> pd.DataFrame:
    return pd.read_parquet(path) if path.exists() else pd.DataFrame()


def _save(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(path)


def fetch_candles(args) -> None:
    budget = Budget(args.budget)
    now = exchange_now_ms(budget)
    coins = universe(budget)
    path = OUT / "candles_1d.parquet"
    have = _load(path)
    last = have.groupby("coin")["t"].max().to_dict() if len(have) else {}
    parts = [have] if len(have) else []
    print(f"[candles] {len(coins)} coins ({sum(c['delisted'] for c in coins)} delisted), "
          f"{len(last)} already on disk")
    for i, c in enumerate(coins):
        coin = c["coin"]
        start = int(last.get(coin, 0))
        if c["delisted"] and coin in last:
            continue                      # a delisted coin's history is final
        if now - start < DAY_MS:
            continue
        rows = post({"type": "candleSnapshot",
                     "req": {"coin": coin, "interval": "1d", "startTime": start, "endTime": now}},
                    budget)
        budget.top_up(len(rows or []) / 60.0)
        if rows:
            df = pd.DataFrame({
                "coin": coin,
                "t": [int(r["t"]) for r in rows],
                "o": [float(r["o"]) for r in rows], "h": [float(r["h"]) for r in rows],
                "l": [float(r["l"]) for r in rows], "c": [float(r["c"]) for r in rows],
                "v": [float(r["v"]) for r in rows],
            })
            parts.append(df)
        if (i + 1) % 25 == 0:
            print(f"[candles] {i + 1}/{len(coins)}", flush=True)
            _save(_dedupe(pd.concat(parts, ignore_index=True)), path)
    out = _dedupe(pd.concat(parts, ignore_index=True)) if parts else pd.DataFrame()
    _save(out, path)
    pd.DataFrame(coins).to_parquet(OUT / "universe.parquet", index=False)
    print(f"[candles] {len(out)} rows, {out['coin'].nunique()} coins → {path}")


def _dedupe(df: pd.DataFrame) -> pd.DataFrame:
    return (df.sort_values(["coin", "t"]).drop_duplicates(["coin", "t"], keep="last")
              .reset_index(drop=True))


def pick_funding_coins(top: int, days: int, now: int) -> list[str]:
    """Coins that were among the `top` most traded on ANY day of the window,
    judged from the daily candles (point-in-time, includes delisted)."""
    cpath = OUT / "candles_1d.parquet"
    if not cpath.exists():
        raise SystemExit("run `candles` first: the coin list is taken from daily volume")
    c = pd.read_parquet(cpath)
    c = c[c["t"] >= now - (days + 30) * DAY_MS].copy()
    c["usd"] = c["c"] * c["v"]
    usd = c.pivot(index="t", columns="coin", values="usd").sort_index()
    liq = usd.rolling(30, min_periods=10).median()
    ranks = liq.rank(axis=1, ascending=False)
    ever = ranks.le(top).any(axis=0)
    score = liq.mean().fillna(0.0)
    return sorted([k for k in ever.index if ever[k]], key=lambda k: -score[k])


def fetch_funding(args) -> None:
    budget = Budget(args.budget)
    now = exchange_now_ms(budget)
    coins = args.coins.split(",") if args.coins else pick_funding_coins(args.top, args.days, now)
    path = OUT / "funding_1h.parquet"
    have = _load(path)
    first = have.groupby("coin")["t"].min().to_dict() if len(have) else {}
    last = have.groupby("coin")["t"].max().to_dict() if len(have) else {}
    parts = [have] if len(have) else []
    want_start = now - args.days * DAY_MS
    print(f"[funding] {len(coins)} coins, {args.days} days, budget {args.budget:g} weight/min")
    t0 = time.time()
    for i, coin in enumerate(coins):
        # two gaps can exist: before what we hold, and after it
        spans = []
        if coin not in first:
            spans.append((want_start, now))
        else:
            if first[coin] - want_start > 2 * 3_600_000:
                spans.append((want_start, int(first[coin]) - 1))
            if now - last[coin] > 2 * 3_600_000:
                spans.append((int(last[coin]) + 1, now))
        n_new = 0
        for start, end in spans:
            cursor = start
            while cursor < end:
                rows = post({"type": "fundingHistory", "coin": coin,
                             "startTime": cursor, "endTime": end}, budget)
                budget.top_up(len(rows or []) / 20.0)
                if not rows:
                    break
                parts.append(pd.DataFrame({
                    "coin": coin,
                    "t": [int(r["time"]) for r in rows],
                    "rate": [float(r["fundingRate"]) for r in rows],
                    "premium": [float(r.get("premium") or 0.0) for r in rows],
                }))
                n_new += len(rows)
                nxt = int(rows[-1]["time"]) + 1
                if nxt <= cursor or len(rows) < 500:
                    break
                cursor = nxt
        print(f"[funding] {i + 1}/{len(coins)} {coin}: +{n_new} rows  "
              f"({time.time() - t0:.0f}s)", flush=True)
        if (i + 1) % 5 == 0:
            _save(_dedupe(pd.concat(parts, ignore_index=True)), path)
    out = _dedupe(pd.concat(parts, ignore_index=True)) if parts else pd.DataFrame()
    _save(out, path)
    print(f"[funding] {len(out)} rows, {out['coin'].nunique()} coins → {path}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("candles")
    c.add_argument("--budget", type=float, default=900.0, help="weight per minute (IP limit 1200)")
    f = sub.add_parser("funding")
    f.add_argument("--days", type=int, default=240)
    f.add_argument("--top", type=int, default=60,
                   help="coins that were ever in the top N by 30-day median volume")
    f.add_argument("--coins", default=None, help="explicit comma list instead of --top")
    f.add_argument("--budget", type=float, default=900.0)
    args = ap.parse_args()
    (fetch_candles if args.cmd == "candles" else fetch_funding)(args)


if __name__ == "__main__":
    main()
