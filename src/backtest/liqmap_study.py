"""Evidence report + replay harness for liq_map. Stdlib only, read-only on the DB.

    python -m src.backtest.liqmap_study --db db/perp_lab_scalp.db
    python -m src.backtest.liqmap_study --db db/perp_lab_scalp.db \\
        --set disp_sigma=2.0 --set exhaust_ratio=0.3 --cost-bps 11

There is no historical position-ledger data anywhere (the venue serves current
state only), so a classic backtest is impossible. What is possible: the live
process records the exact feature row it saw every 30 s (`liqmap_snapshots`).
This tool re-runs the same pure `decide()` over those rows — with any
thresholds — and measures forward returns from the recorded mids.

Sections
  1. Ledger health  can the map be trusted at all (open-interest coverage)
  2. Live events    markouts of the events the running process actually fired
  3. Replay         decide() re-run over the snapshots with the given params
  4. Control        "fade every equal displacement, ledger ignored" — the
                    number liq_map has to beat, otherwise the ledger adds nothing;
                    plus the same fades sorted by burnt / left (dose-response)
  5. Verdict        the kill criteria of research/STRATEGY_V2.md, evaluated

Statistics are clustered: one market-wide flush fires on several symbols at
once, those are one observation, not eight. Events are grouped into 15-minute
buckets and the t-stat is computed over bucket means.
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import sqlite3
import statistics
from collections import defaultdict
from dataclasses import dataclass, fields

from ..signals.liq_map import LiqMapParams, decide

HORIZONS_S = (60, 300, 900, 1800, 3600)
PRIMARY_H = 1800
CLUSTER_S = 900
MAJORS = ("BTC", "ETH", "SOL", "HYPE")

# Pre-registered kill criteria (research/STRATEGY_V2.md §6). Do not tune.
K_MIN_COVERAGE       = 0.30
K_MIN_EVENTS_PER_DAY = 1.0
K_CHECK_1_N          = 40      # clusters
K_CHECK_2_N          = 100
K_CHECK_2_MIN_NET    = 5.0     # bps
K_CHECK_2_MIN_T      = 1.5
K_MIN_EDGE_VS_CTRL   = 5.0     # bps
K_DOSE_MIN_CLUSTERS  = 30
K_DOSE_MIN_DIFF      = 5.0     # bps: fades after burnt flow must beat fades after none by this


@dataclass
class Ev:
    ts:        float
    symbol:    str
    kind:      str
    direction: int
    px0:       float
    r:         dict          # horizon → gross signed bps (may miss keys)
    source:    str = "live"
    row:       dict | None = None    # feature row at the event (replay / control only)


class Series:
    """Recorded mids of one symbol, for forward-return lookups."""

    def __init__(self):
        self.ts: list[float] = []
        self.mid: list[float] = []
        self.rows: list[dict] = []

    def px_at(self, t: float, horizon: float) -> float | None:
        i = bisect.bisect_left(self.ts, t)
        if i >= len(self.ts):
            return None
        if self.ts[i] - t > max(45.0, 0.05 * horizon):
            return None          # recording gap: no honest price for that time
        return self.mid[i]

    def markout(self, t0: float, px0: float, direction: int, h: int) -> float | None:
        px = self.px_at(t0 + h, h)
        if px is None or px0 <= 0:
            return None
        return direction * (px / px0 - 1.0) * 10_000.0


def load(db_path: str) -> tuple[dict[str, Series], list[Ev]]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    series: dict[str, Series] = defaultdict(Series)
    try:
        for ts, sym, mark, mid, row in con.execute(
                "SELECT ts, symbol, mark, mid, row FROM liqmap_snapshots ORDER BY ts"):
            px = mid or mark
            if not px:
                continue
            try:
                r = json.loads(row)
            except ValueError:
                continue
            r["ts"] = ts
            s = series[sym]
            s.ts.append(float(ts)); s.mid.append(float(px)); s.rows.append(r)
        events: list[Ev] = []
        for (ts, sym, kind, direction, px0, r60, r300, r900, r1800, r3600) in con.execute(
                "SELECT ts, symbol, kind, direction, px0, r60, r300, r900, r1800, r3600 "
                "FROM liqmap_events ORDER BY ts"):
            r = {h: v for h, v in zip(HORIZONS_S, (r60, r300, r900, r1800, r3600)) if v is not None}
            events.append(Ev(ts, sym, kind, int(direction), px0, r))
    except sqlite3.OperationalError as e:
        raise SystemExit(f"cannot read liq_map tables from {db_path}: {e}\n"
                         f"(has the trader run with liq_map.enabled: true?)")
    finally:
        con.close()
    return dict(series), events


def fill_markouts(events: list[Ev], series: dict[str, Series]) -> None:
    for ev in events:
        s = series.get(ev.symbol)
        if s is None:
            continue
        for h in HORIZONS_S:
            if h not in ev.r:
                m = s.markout(ev.ts, ev.px0, ev.direction, h)
                if m is not None:
                    ev.r[h] = m


def replay(series: dict[str, Series], p: LiqMapParams) -> tuple[list[Ev], dict[str, int]]:
    events: list[Ev] = []
    reasons: dict[str, int] = defaultdict(int)
    for sym, s in series.items():
        last: dict[tuple[str, int], float] = {}
        for ts, mid, row in zip(s.ts, s.mid, s.rows):
            dec, why = decide(row, p)
            reasons[why] += 1
            if dec is None:
                continue
            key = (dec.kind, dec.direction)
            if ts - last.get(key, -1e18) < p.cooldown_s:
                continue
            last[key] = ts
            events.append(Ev(ts, sym, dec.kind, dec.direction, mid, {}, "replay", row))
    fill_markouts(events, series)
    events.sort(key=lambda e: e.ts)
    return events, dict(reasons)


def control(series: dict[str, Series], p: LiqMapParams) -> list[Ev]:
    """Fade every 5-minute displacement of the same size, no ledger involved."""
    events: list[Ev] = []
    for sym, s in series.items():
        last: dict[int, float] = {}
        for ts, mid, row in zip(s.ts, s.mid, s.rows):
            ret = row.get("ret_300")
            sigma5 = row.get("sigma_5m") or 0.0
            if ret is None or sigma5 <= 0 or abs(ret) < p.disp_sigma * sigma5:
                continue
            direction = -1 if ret > 0 else 1
            if ts - last.get(direction, -1e18) < p.cooldown_s:
                continue
            last[direction] = ts
            events.append(Ev(ts, sym, "control", direction, mid, {}, "control", row))
    fill_markouts(events, series)
    return events


def dose_response(ctrl: list[Ev], p: LiqMapParams, cost_bps: float) -> dict[str, "Stat"]:
    """The efficient test of the thesis. Take every displacement fade (hundreds
    per day, no ledger involved) and sort it by what the ledger said at that
    moment. If the ledger carries information, fades after a lot of burnt
    forced flow do better than fades after none, and fades into remaining fuel
    do worse. Needs far fewer days than waiting for full-threshold events."""
    burnt_bins: dict[str, list[Ev]] = {"burnt = 0": [], "0 < burnt <= 5% v5": [],
                                       "5% < burnt <= 15% v5": [], "burnt > 15% v5": []}
    left_bins: dict[str, list[Ev]] = {"left <= ratio x burnt": [], "left >  ratio x burnt": []}
    for ev in ctrl:
        row = ev.row or {}
        v5 = row.get("v5_med") or 0.0
        if v5 <= 0:
            continue
        side = "dn" if ev.direction > 0 else "up"       # fading a drop = longs were the swept side
        burnt = row.get(f"swept_{side}_{p.sweep_window_s}") or 0.0
        left = row.get(f"fuel_{side}_{p.fuel_band_bps}") or 0.0
        x = burnt / v5
        key = ("burnt = 0" if burnt <= 0 else "0 < burnt <= 5% v5" if x <= 0.05
               else "5% < burnt <= 15% v5" if x <= 0.15 else "burnt > 15% v5")
        burnt_bins[key].append(ev)
        if burnt > 0:
            left_bins["left <= ratio x burnt" if left <= p.exhaust_ratio * burnt
                      else "left >  ratio x burnt"].append(ev)
    out: dict[str, Stat] = {}
    print(f"\n  fade markout @{PRIMARY_H}s by ledger state at the displacement "
          f"(gross bps; net = gross - {cost_bps:g})")
    print("  bucket                     |   n  clusters | gross mean  median   hit% |     t")
    for name, evs in list(burnt_bins.items()) + list(left_bins.items()):
        g = stat(evs, PRIMARY_H)
        out[name] = g
        hit = "—" if g.hit != g.hit else f"{g.hit * 100:5.1f}"
        print(f"  {name:26} | {g.n:4d}  {g.k:8d} | {_fmt(g.mean, 10)} {_fmt(g.median)} {hit:>6} |"
              f" {_fmt(g.t, 5, 2)}")
    return out


# ─── statistics ──────────────────────────────────────────────────────────

@dataclass
class Stat:
    n: int = 0             # events
    k: int = 0             # independent clusters
    mean: float = float("nan")
    median: float = float("nan")
    t: float = float("nan")
    hit: float = float("nan")


def stat(events: list[Ev], h: int, cost_bps: float = 0.0, late: bool = False) -> Stat:
    """late=True: enter 60 s after the event (what a 30 s polling loop gets)."""
    by_cluster: dict[int, list[float]] = defaultdict(list)
    vals: list[float] = []
    for ev in events:
        v = ev.r.get(h)
        if v is None:
            continue
        if late:
            v60 = ev.r.get(60)
            if v60 is None:
                continue
            v -= v60
        v -= cost_bps
        vals.append(v)
        by_cluster[int(ev.ts // CLUSTER_S)].append(v)
    if not vals:
        return Stat()
    cl = [statistics.fmean(v) for v in by_cluster.values()]
    st = Stat(n=len(vals), k=len(cl), mean=statistics.fmean(cl),
              median=statistics.median(vals),
              hit=sum(1 for v in vals if v > 0) / len(vals))
    if len(cl) >= 3:
        sd = statistics.stdev(cl)
        if sd > 0:
            st.t = st.mean / (sd / math.sqrt(len(cl)))
    return st


def _fmt(x: float, w: int = 7, d: int = 1) -> str:
    return f"{'—':>{w}}" if x != x else f"{x:>{w}.{d}f}"


def table(title: str, events: list[Ev], cost_bps: float) -> None:
    print(f"\n{title}  (n={len(events)})")
    if not events:
        print("  no events")
        return
    print("  horizon |   n  clusters | gross mean  median   hit% |"
          f" net@{cost_bps:g}bps   t  | late-entry net")
    for h in HORIZONS_S:
        g = stat(events, h)
        nt = stat(events, h, cost_bps)
        lt = stat(events, h, cost_bps, late=True) if h > 60 else Stat()
        hit = "—" if g.hit != g.hit else f"{g.hit * 100:5.1f}"
        print(f"  {h:>5}s  | {g.n:4d}  {g.k:8d} | {_fmt(g.mean, 10)} {_fmt(g.median)} {hit:>6} |"
              f" {_fmt(nt.mean, 9)} {_fmt(nt.t, 5, 2)} | {_fmt(lt.mean, 9)}")


def health(series: dict[str, Series], p: LiqMapParams) -> dict[str, float]:
    print("\n1. LEDGER HEALTH  (share of exchange open interest the ledger sees)")
    print("  sym    rows   days | cov_long p10/p50 | cov_short p10/p50 | rows usable")
    med: dict[str, float] = {}
    for sym in sorted(series):
        s = series[sym]
        cl = sorted(r["cov_long"] for r in s.rows if r.get("cov_long") is not None)
        cs = sorted(r["cov_short"] for r in s.rows if r.get("cov_short") is not None)
        if not cl or not cs:
            print(f"  {sym:5} {len(s.rows):6d}   no coverage data (no OI feed?)")
            continue
        q = lambda a, f: a[min(len(a) - 1, int(f * len(a)))]
        usable = sum(1 for r in s.rows
                     if (r.get("cov_long") or 0) >= p.min_coverage
                     and (r.get("cov_short") or 0) >= p.min_coverage) / len(s.rows)
        days = (s.ts[-1] - s.ts[0]) / 86_400.0
        med[sym] = min(q(cl, 0.5), q(cs, 0.5))
        print(f"  {sym:5} {len(s.rows):6d} {days:6.2f} | {q(cl, 0.1):7.1%} {q(cl, 0.5):7.1%} |"
              f" {q(cs, 0.1):8.1%} {q(cs, 0.5):7.1%} | {usable:6.1%}")
    return med


def verdict(series: dict[str, Series], cov_med: dict[str, float],
            ex: list[Ev], ctrl: list[Ev], cost_bps: float, source: str,
            dose: dict[str, "Stat"] | None = None) -> None:
    print(f"\n5. VERDICT  (exhaustion events from: {source}; primary horizon {PRIMARY_H}s; "
          f"cost {cost_bps:g} bps)")
    span_days = 0.0
    for s in series.values():
        if s.ts:
            span_days = max(span_days, (s.ts[-1] - s.ts[0]) / 86_400.0)

    majors = [cov_med[s] for s in MAJORS if s in cov_med]
    if not majors:
        print("  K1 coverage      PENDING  no coverage data yet")
    elif span_days < 2.0:
        print(f"  K1 coverage      PENDING  {span_days:.1f}d recorded, judged after 2d "
              f"(majors median now {min(majors):.0%})")
    else:
        ok = min(majors) >= K_MIN_COVERAGE
        print(f"  K1 coverage      {'PASS' if ok else 'KILL'}     worst major median "
              f"{min(majors):.0%} vs required {K_MIN_COVERAGE:.0%}")

    if span_days < 7.0:
        rate = len(ex) / span_days if span_days > 0 else 0.0
        print(f"  K2 frequency     PENDING  {len(ex)} events in {span_days:.1f}d "
              f"({rate:.1f}/day), judged after 7d")
    else:
        rate = len(ex) / span_days
        ok = rate >= K_MIN_EVENTS_PER_DAY
        print(f"  K2 frequency     {'PASS' if ok else 'KILL'}     {rate:.1f} events/day vs "
              f"required {K_MIN_EVENTS_PER_DAY:g}")

    net = stat(ex, PRIMARY_H, cost_bps)
    c = stat(ctrl, PRIMARY_H, cost_bps)
    if net.k < K_CHECK_1_N:
        print(f"  K3 edge          PENDING  {net.k} independent clusters, first checkpoint at "
              f"{K_CHECK_1_N} (net mean so far {_fmt(net.mean, 0)} bps — not evidence yet)")
    elif net.k < K_CHECK_2_N:
        bad = net.mean < 0 and (net.t == net.t and net.t < -1.0)
        print(f"  K3 edge @{K_CHECK_1_N:<3}     {'KILL' if bad else 'CONTINUE'}  net mean "
              f"{_fmt(net.mean, 0)} bps, t={_fmt(net.t, 0, 2)} "
              f"(kill if mean<0 and t<-1; next checkpoint {K_CHECK_2_N})")
    else:
        ok = (net.mean >= K_CHECK_2_MIN_NET and net.t == net.t and net.t >= K_CHECK_2_MIN_T)
        print(f"  K3 edge @{K_CHECK_2_N:<3}     {'PASS' if ok else 'KILL'}     net mean "
              f"{_fmt(net.mean, 0)} bps (need >= {K_CHECK_2_MIN_NET:g}), "
              f"t={_fmt(net.t, 0, 2)} (need >= {K_CHECK_2_MIN_T:g})")
    if net.k >= K_CHECK_1_N and c.k >= K_CHECK_1_N:
        edge = net.mean - c.mean
        ok = edge >= K_MIN_EDGE_VS_CTRL
        print(f"  K4 vs control    {'PASS' if ok else 'KILL'}     liq_map {_fmt(net.mean, 0)} vs "
              f"ledger-blind fade {_fmt(c.mean, 0)} → {edge:+.1f} bps "
              f"(need >= {K_MIN_EDGE_VS_CTRL:g})")
    else:
        print(f"  K4 vs control    PENDING  needs {K_CHECK_1_N} clusters on both "
              f"(liq_map {net.k}, control {c.k})")
    # K5: does the ledger sort fade outcomes at all? Uses every displacement,
    # so it matures weeks before K3.
    zero = (dose or {}).get("burnt = 0", Stat())
    some = [(dose or {}).get(k, Stat()) for k in ("5% < burnt <= 15% v5", "burnt > 15% v5")]
    k_some = sum(s.k for s in some)
    if zero.k < K_DOSE_MIN_CLUSTERS or k_some < K_DOSE_MIN_CLUSTERS:
        print(f"  K5 information   PENDING  needs {K_DOSE_MIN_CLUSTERS} clusters with burnt > 5% of "
              f"v5 (have {k_some}) and with burnt = 0 (have {zero.k})")
    else:
        mean_some = sum(s.mean * s.k for s in some if s.k) / k_some
        diff = mean_some - zero.mean
        ok = diff >= K_DOSE_MIN_DIFF
        print(f"  K5 information   {'PASS' if ok else 'KILL'}     fades after burnt > 5% v5: "
              f"{mean_some:+.1f} bps vs after none: {zero.mean:+.1f} → {diff:+.1f} "
              f"(need >= {K_DOSE_MIN_DIFF:g})")
    print("  Any KILL → set signals.enabled.liq_map: false. Do not retune and re-run "
          "on the same data.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--db", default="db/perp_lab_scalp.db")
    ap.add_argument("--cost-bps", type=float, default=7.3,
                    help="round-trip cost per trade (maker in + taker out ≈ 7.3, all taker ≈ 11)")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="override a LiqMapParams field for the replay (repeatable)")
    args = ap.parse_args()

    over = {}
    names = {f.name: f for f in fields(LiqMapParams)}
    for kv in args.set:
        k, _, v = kv.partition("=")
        if k not in names:
            raise SystemExit(f"unknown param {k!r}; known: {', '.join(names)}")
        over[k] = type(names[k].default)(float(v))
    params = LiqMapParams(**over)

    series, live = load(args.db)
    n_rows = sum(len(s.rows) for s in series.values())
    print(f"db={args.db}  snapshots={n_rows}  symbols={len(series)}  live_events={len(live)}")
    if over:
        print(f"replay overrides: {over}   ← exploratory; the verdict below is only "
              f"binding at the pre-registered defaults")
    if n_rows == 0:
        raise SystemExit("no snapshots recorded yet")

    cov = health(series, params)

    fill_markouts(live, series)
    print("\n2. LIVE EVENTS  (fired by the running process, entry = mid at the event)")
    table("  exhaustion (traded leg)", [e for e in live if e.kind == "exhaustion"], args.cost_bps)
    table("  ignition (shadow leg, with the move)", [e for e in live if e.kind == "ignition"],
          args.cost_bps)

    rep, reasons = replay(series, params)
    print("\n3. REPLAY  (decide() over recorded snapshots)")
    tot = sum(reasons.values()) or 1
    print("  why nothing fired, share of rows: " + "  ".join(
        f"{k}={v / tot:.1%}" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])))
    rex = [e for e in rep if e.kind == "exhaustion"]
    table("  exhaustion", rex, args.cost_bps)
    table("  ignition", [e for e in rep if e.kind == "ignition"], args.cost_bps)

    ctrl = control(series, params)
    print("\n4. CONTROL  (fade every displacement >= disp_sigma, ledger ignored)")
    table("  ledger-blind fade", ctrl, args.cost_bps)
    dose = dose_response(ctrl, params, args.cost_bps)

    live_ex = [e for e in live if e.kind == "exhaustion"]
    use_live = not over and len(live_ex) >= len(rex)
    verdict(series, cov, live_ex if use_live else rex, ctrl, args.cost_bps,
            "live" if use_live else "replay", dose)


if __name__ == "__main__":
    main()
