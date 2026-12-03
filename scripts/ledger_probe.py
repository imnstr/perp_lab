"""One-shot liquidation-map probe. No keys, read-only, public endpoints.

Crawls the first N seed accounts from the leaderboard file (same order the
trader uses: max of account value and day volume), builds the position ledger
and prints, per symbol: how much of open interest the ledger sees and how many
USD of forced flow sit within 0.25 / 0.5 / 1 / 2 / 5 % of mark.

    python -m scripts.ledger_probe --top 1500 --rate 4
    python -m scripts.ledger_probe --top 4000 --rate 4 --save db/ledger_state.json

`--save` writes the state file the trader loads on boot (warm start).
Budget: --rate 4 = 480 weight/min of the 1200/min per-IP REST limit. Do not run
it at high rate next to a booting trader (warmup candles use the same budget).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time

import httpx

from src.data.position_ledger import PositionLedger, BANDS_BPS
from src.data.ledger_poller import LedgerPoller

DEFAULT_SYMBOLS = "BTC,ETH,SOL,HYPE,DOGE,AVAX,LINK,SUI"


async def fetch_ctx(endpoint: str, symbols: list[str]) -> dict[str, dict]:
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(endpoint.rstrip("/") + "/info", json={"type": "metaAndAssetCtxs"})
        r.raise_for_status()
        meta, ctxs = r.json()
    out: dict[str, dict] = {}
    for u, cx in zip(meta["universe"], ctxs):
        if u["name"] in symbols:
            out[u["name"]] = {
                "mark": float(cx["markPx"]),
                "oi": float(cx["openInterest"]),
                "day_ntl": float(cx.get("dayNtlVlm") or 0.0),
            }
    return out


def _usd(x: float) -> str:
    if x >= 1e9:
        return f"{x / 1e9:6.2f}B"
    if x >= 1e6:
        return f"{x / 1e6:6.1f}M"
    return f"{x / 1e3:6.0f}k"


def report(ledger: PositionLedger, ctx: dict[str, dict], now: float) -> list[dict]:
    rows = []
    print()
    hdr = "sym    cov_L  cov_S   pos  5m_vol | LONGS at risk below mark (forced sells)"
    print(hdr + " " * 6 + "| SHORTS at risk above mark (forced buys)")
    bands = "".join(f"{b / 100:>7.2f}%" for b in BANDS_BPS)
    print(" " * 34 + "|" + bands + "      |" + bands)
    for sym in ledger.symbols:
        if sym not in ctx:
            continue
        mark, oi = ctx[sym]["mark"], ctx[sym]["oi"]
        sc = ledger.scan(sym, mark, now)
        v5 = ctx[sym]["day_ntl"] / 288.0
        cov_l = sc.long_sz / oi if oi else 0.0
        cov_s = sc.short_sz / oi if oi else 0.0
        dn = "".join(f"{_usd(x):>8}" for x in sc.fuel_dn)
        up = "".join(f"{_usd(x):>8}" for x in sc.fuel_up)
        print(f"{sym:5} {cov_l:6.1%} {cov_s:6.1%} {sc.n_pos:5d} {_usd(v5)} |{dn}      |{up}")
        rows.append({"symbol": sym, "mark": mark, "oi_usd": oi * mark, "cov_long": cov_l,
                     "cov_short": cov_s, "n_pos": sc.n_pos, "v5_mean_usd": v5,
                     "fuel_dn": dict(zip(BANDS_BPS, sc.fuel_dn)),
                     "fuel_up": dict(zip(BANDS_BPS, sc.fuel_up))})
    print("\ncov_L / cov_S = share of exchange open interest visible in the ledger "
          "(longs / shorts).\n5m_vol = 24h notional volume / 288 (mean, not median).")
    return rows


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoint", default="https://api.hyperliquid.xyz")
    ap.add_argument("--symbols", default=DEFAULT_SYMBOLS)
    ap.add_argument("--top", type=int, default=1500, help="how many seed accounts to poll")
    ap.add_argument("--rate", type=float, default=4.0, help="requests per second")
    ap.add_argument("--min-account-usd", type=float, default=10_000.0)
    ap.add_argument("--joint-beta", type=float, default=0.8)
    ap.add_argument("--save", default=None, help="write trader warm-start state here")
    ap.add_argument("--json", default=None, help="write the report rows as JSON here")
    ap.add_argument("--dump-raw", default=None, help="append raw account states (jsonl)")
    args = ap.parse_args()

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    ctx = await fetch_ctx(args.endpoint, symbols)
    ledger = PositionLedger(symbols, joint_beta=args.joint_beta)
    poller = LedgerPoller(
        ledger, args.endpoint, mark_fn=lambda s: ctx.get(s, {}).get("mark"),
        rate_per_s=args.rate, seed_min_account_usd=args.min_account_usd,
        seed_max_accounts=args.top, state_path=args.save,
    )
    n = await poller.seed_from_leaderboard()
    if n == 0:
        raise SystemExit("leaderboard seed returned nothing — endpoint down or changed")
    todo = [a for a, _ in sorted(poller._unpolled.items(), key=lambda kv: -kv[1])][: args.top]
    print(f"[probe] polling {len(todo)} accounts at {args.rate}/s "
          f"(~{len(todo) / args.rate / 60:.1f} min)")

    raw_f = open(args.dump_raw, "a") if args.dump_raw else None
    if raw_f is not None:
        orig = ledger.apply_state

        def tee(addr, raw, ts):
            raw_f.write(json.dumps({"addr": addr, "ts": ts, "state": raw}) + "\n")
            return orig(addr, raw, ts)
        ledger.apply_state = tee        # type: ignore[method-assign]

    sem = asyncio.Semaphore(4)
    t0 = time.time()

    async def one(addr: str):
        async with sem:
            await poller.poll_one(addr)

    tasks = []
    for i, addr in enumerate(todo):
        while time.time() < poller._backoff_until:
            await asyncio.sleep(1.0)
        tasks.append(asyncio.create_task(one(addr)))
        await asyncio.sleep(1.0 / args.rate)
        if (i + 1) % 500 == 0:
            c = poller.counters
            print(f"[probe] {i + 1}/{len(todo)}  ok={c['polls_ok']} err={c['polls_err']} "
                  f"429={c['throttled']}  {time.time() - t0:.0f}s")
    await asyncio.gather(*tasks, return_exceptions=True)
    if raw_f is not None:
        raw_f.close()

    ctx = await fetch_ctx(args.endpoint, symbols)       # fresh marks for the report
    rows = report(ledger, ctx, time.time())
    st = poller.stats()
    print(f"\n[probe] polls ok={st['polls_ok']} err={st['polls_err']} 429={st['throttled']} "
          f"accounts_with_tracked_pos={st['ledger']['accounts_with_tracked_pos']} "
          f"elapsed={time.time() - t0:.0f}s")
    if args.json:
        with open(args.json, "w") as f:
            json.dump({"ts": time.time(), "top": len(todo), "rows": rows, "stats": st}, f, indent=1)
    if args.save:
        poller.save_state()
        print(f"[probe] state saved → {args.save}")
    await poller.aclose()


if __name__ == "__main__":
    asyncio.run(main())
