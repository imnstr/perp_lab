"""Tests for the position ledger, its poller's scheduling, the liq_map decision
and the shadow book. Stdlib only:

    python -m unittest tests.test_liq_map -v
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest

from src.data.candles import Candle
from src.data.ledger_poller import LedgerPoller, parse_leaderboard, refresh_interval_s
from src.data.market_state import MarketState
from src.data.position_ledger import (
    PositionLedger, parse_clearinghouse_state, URGENT_DELAY_CROSS_S,
)
from src.signals.liq_map import LiqMap, LiqMapParams, decide
from src.strategy.liqmap_shadow import LiqMapShadow

SYMS = frozenset({"BTC", "ETH"})


def _leg(coin, szi, px, max_lev, liq, lev_type="cross", lev=10):
    return {"type": "oneWay", "position": {
        "coin": coin, "szi": str(szi), "entryPx": str(px),
        "positionValue": str(abs(szi) * px),
        "leverage": {"type": lev_type, "value": lev},
        "liquidationPx": None if liq is None else str(liq),
        "maxLeverage": max_lev, "marginUsed": "0",
    }}


def _state(account_value, maint, legs):
    ntl = sum(float(l["position"]["positionValue"]) for l in legs)
    summ = {"accountValue": str(account_value), "totalNtlPos": str(ntl),
            "totalRawUsd": "0", "totalMarginUsed": "0"}
    return {"marginSummary": summ, "crossMarginSummary": summ,
            "crossMaintenanceMarginUsed": str(maint), "assetPositions": legs}


def _venue_liq(px, szi, max_lev, account_value, maint):
    """Venue formula for a single-coin shock (see position_ledger docstring)."""
    s = 1.0 if szi > 0 else -1.0
    m = 1.0 / (2 * max_lev)
    a = s * abs(szi) * px * (1 - m * s)
    return px * (1 - (account_value - maint) / a)


class ParseTests(unittest.TestCase):
    def test_single_cross_leg_keeps_venue_level(self):
        liq = _venue_liq(50_000, 2.0, 40, 10_000, 1_250)
        raw = _state(10_000, 1_250, [_leg("BTC", 2.0, 50_000, 40, liq)])
        for beta in (0.0, 0.8, 1.0):
            a = parse_clearinghouse_state("0xa", raw, 0.0, SYMS, joint_beta=beta)
            self.assertAlmostEqual(a.positions["BTC"].liq_px, liq, places=6)
        self.assertLess(liq, 50_000)

    def test_formula_reproduces_live_venue_number(self):
        # Values read from the public API on 2026-12-04 for a 5-leg cross short
        # book: BTC leg szi=-100.73942, positionValue=5067495.04, maxLeverage=40,
        # account value 4462848.80, maintenance 428951.22 → liquidationPx 89851.53.
        px = 5067495.04426 / 100.73942
        got = _venue_liq(px, -100.73942, 40, 4462848.799529, 428951.217755)
        self.assertAlmostEqual(got, 89851.534, delta=1.0)

    def test_correlated_book_is_closer_than_venue_says(self):
        e = 4_460_000.0
        maint = 5e6 / 80 + 6e6 / 50
        liq_btc = _venue_liq(50_000, -100.0, 40, e, maint)
        liq_eth = _venue_liq(1_500, -4000.0, 25, e, maint)
        raw = _state(e, maint, [_leg("BTC", -100.0, 50_000, 40, liq_btc),
                                _leg("ETH", -4000.0, 1_500, 25, liq_eth)])
        venue = parse_clearinghouse_state("0xa", raw, 0.0, SYMS, joint_beta=0.0)
        joint = parse_clearinghouse_state("0xa", raw, 0.0, SYMS, joint_beta=1.0)
        self.assertAlmostEqual(venue.positions["BTC"].liq_px, liq_btc, places=4)
        # uniform shock: x = slack / (|a_btc| + |a_eth|)
        x = (e - maint) / (5e6 * 1.0125 + 6e6 * 1.02)
        self.assertAlmostEqual(joint.positions["BTC"].liq_px, 50_000 * (1 + x), delta=0.5)
        self.assertAlmostEqual(joint.positions["ETH"].liq_px, 1_500 * (1 + x), delta=0.05)
        self.assertLess(joint.positions["BTC"].liq_px, venue.positions["BTC"].liq_px)

    def test_hedge_leg_gets_no_level(self):
        e, maint = 500_000.0, 150_000.0
        raw = _state(e, maint, [
            _leg("BTC", 20.0, 50_000, 40, _venue_liq(50_000, 20.0, 40, e, maint)),      # +1M
            _leg("ETH", -6000.0, 1_500, 25, _venue_liq(1_500, -6000.0, 25, e, maint)),  # -9M
        ])
        a = parse_clearinghouse_state("0xa", raw, 0.0, SYMS, joint_beta=0.8)
        self.assertIsNone(a.positions["BTC"].liq_px)       # long leg gains when the book dies
        self.assertIsNotNone(a.positions["ETH"].liq_px)
        self.assertGreater(a.positions["ETH"].liq_px, 1_500)

    def test_hidden_collateral_never_creates_a_nearer_level(self):
        # Perp-only equity says 80k of margin is available, but the venue puts
        # the BTC level 60% away: collateral outside this endpoint backs the
        # account. A leg with no venue level must be priced off the venue's
        # implied margin (118.5k), not off the perp-only 80k.
        raw = _state(100_000.0, 20_000.0, [
            _leg("BTC", 4.0, 50_000, 40, 20_000),
            _leg("ETH", 100.0, 1_500, 25, None),
        ])
        a = parse_clearinghouse_state("0xa", raw, 0.0, SYMS, joint_beta=1.0)
        implied = (1 - 20_000 / 50_000) * 200_000 * (1 - 1 / 80)
        denom = 200_000 * (1 - 1 / 80) + 150_000 * (1 - 1 / 50)
        self.assertAlmostEqual(a.positions["ETH"].liq_px, 1_500 * (1 - implied / denom), places=6)
        self.assertLess(a.positions["ETH"].liq_px, 1_500 * (1 - 80_000 / denom))
        # no venue level on any leg → nothing to anchor on → no level at all
        raw = _state(100_000.0, 20_000.0, [_leg("BTC", 4.0, 50_000, 40, None),
                                           _leg("ETH", 100.0, 1_500, 25, None)])
        a = parse_clearinghouse_state("0xa", raw, 0.0, SYMS, joint_beta=1.0)
        self.assertIsNone(a.positions["BTC"].liq_px)
        self.assertIsNone(a.positions["ETH"].liq_px)

    def test_isolated_uses_venue_level_untouched(self):
        raw = _state(1e6, 1e4, [
            _leg("BTC", 1.0, 50_000, 40, 48_000, lev_type="isolated", lev=20),
            _leg("ETH", 5000.0, 1_500, 25, 1_300),
        ])
        a = parse_clearinghouse_state("0xa", raw, 0.0, SYMS, joint_beta=1.0)
        self.assertEqual(a.positions["BTC"].liq_px, 48_000)
        self.assertTrue(a.positions["BTC"].isolated)

    def test_malformed_payloads(self):
        self.assertIsNone(parse_clearinghouse_state("0xa", None, 0.0, SYMS))
        self.assertIsNone(parse_clearinghouse_state("0xa", {"assetPositions": "x"}, 0.0, SYMS))
        a = parse_clearinghouse_state("0xa", {"assetPositions": [{"position": {"coin": "BTC"}}, 7]},
                                      0.0, SYMS)
        self.assertEqual(a.positions, {})

    def test_untracked_coins_count_for_comovement_only(self):
        e, maint = 100_000.0, 20_000.0
        raw = _state(e, maint, [
            _leg("BTC", 4.0, 50_000, 40, _venue_liq(50_000, 4.0, 40, e, maint)),
            _leg("PEPE", 1e9, 0.0002, 10, None),
        ])
        solo = parse_clearinghouse_state("0xa", raw, 0.0, SYMS, joint_beta=0.0)
        joint = parse_clearinghouse_state("0xa", raw, 0.0, SYMS, joint_beta=1.0)
        self.assertEqual(set(joint.positions), {"BTC"})
        self.assertEqual(joint.n_positions, 2)
        self.assertGreater(joint.positions["BTC"].liq_px, solo.positions["BTC"].liq_px)


def _iso_long(addr_px_liq_sz):
    px, liq, sz = addr_px_liq_sz
    return _state(1e5, 1e3, [_leg("BTC", sz, px, 40, liq, lev_type="isolated", lev=20)])


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.L = PositionLedger(["BTC", "ETH"], joint_beta=0.8)

    def test_fuel_bands_are_cumulative_and_sided(self):
        t = 1000.0
        self.L.apply_state("0x1", _iso_long((50_000, 49_900, 1.0)), t)   # 20 bps below
        self.L.apply_state("0x2", _iso_long((50_000, 49_600, 2.0)), t)   # 80 bps below
        self.L.apply_state("0x3", _iso_long((50_000, 47_000, 4.0)), t)   # 600 bps: outside
        self.L.apply_state("0x4", _state(1e5, 1e3, [
            _leg("BTC", -3.0, 50_000, 40, 50_200, lev_type="isolated")]), t)  # 40 bps above
        sc = self.L.scan("BTC", 50_000, t + 1)
        self.assertEqual(sc.fuel_dn, (50_000.0, 50_000.0, 150_000.0, 150_000.0, 150_000.0))
        self.assertEqual(sc.fuel_up, (0.0, 150_000.0, 150_000.0, 150_000.0, 150_000.0))
        self.assertEqual((sc.long_sz, sc.short_sz), (7.0, 3.0))
        row = self.L.features("BTC", t + 1, oi_base=10.0)
        self.assertAlmostEqual(row["cov_long"], 0.7)
        self.assertAlmostEqual(row["cov_short"], 0.3)
        # research-only cohort fields: all four accounts hold $100k of equity → "mid"
        self.assertEqual(row["net_usd_mid"], (7.0 - 3.0) * 50_000)
        self.assertEqual((row["net_usd_small"], row["net_usd_whale"]), (0.0, 0.0))
        self.assertEqual((row["uw_long_usd"], row["uw_short_usd"]), (0.0, 0.0))
        sc = self.L.scan("BTC", 49_950, t + 3)                 # everyone entered at 50,000
        self.assertEqual(sc.uw_long, 7.0 * 49_950)             # all three longs are under water
        self.assertEqual(sc.uw_short, 0.0)

    def test_crossing_lifecycle_confirmed(self):
        t = 1000.0
        self.L.apply_state("0x1", _iso_long((50_000, 49_900, 2.0)), t)
        self.L.scan("BTC", 50_000, t + 1)
        self.assertEqual(self.L.swept("BTC", "long", 300, t + 1), 0.0)
        sc = self.L.scan("BTC", 49_850, t + 3)                 # through the level
        self.assertEqual(sc.n_crossed_new, 1)
        self.assertEqual(sc.fuel_dn[-1], 0.0)                  # burnt, no longer fuel
        self.assertAlmostEqual(self.L.swept("BTC", "long", 300, t + 3), 2.0 * 49_850)
        self.assertEqual(self.L.last_sweep_age("BTC", "long", t + 13), 10.0)
        # re-poll is queued, but not before the venue had time to act
        self.assertIsNone(self.L.pop_urgent(t + 3))
        self.assertEqual(self.L.pop_urgent(t + 3 + URGENT_DELAY_CROSS_S), "0x1")
        self.L.apply_state("0x1", _state(0, 0, []), t + 6)     # position gone
        self.assertEqual(self.L.counters["cross_confirmed"], 1)
        self.assertAlmostEqual(
            self.L.swept("BTC", "long", 300, t + 6, confirmed_only=True), 2.0 * 49_850)
        self.assertEqual(self.L.scan("BTC", 49_850, t + 8).n_pos, 0)

    def test_unverified_crossing_expires_until_confirmed(self):
        # poller throttled / dead: a crossing nobody re-checked must not sit in
        # "burnt" for the whole window and fake an exhaustion
        t = 1000.0
        self.L.apply_state("0x1", _iso_long((50_000, 49_900, 2.0)), t)
        self.L.scan("BTC", 50_000, t + 1)
        self.L.scan("BTC", 49_850, t + 3)
        self.assertGreater(self.L.swept("BTC", "long", 300, t + 20), 0.0)
        self.assertEqual(self.L.swept("BTC", "long", 300, t + 3 + 31), 0.0)
        self.assertIsNone(self.L.last_sweep_age("BTC", "long", t + 3 + 31))
        self.L.apply_state("0x1", _state(0, 0, []), t + 90)    # late re-poll confirms it
        self.assertAlmostEqual(self.L.swept("BTC", "long", 300, t + 91), 2.0 * 49_850)
        self.assertEqual(self.L.last_sweep_age("BTC", "long", t + 91), 88.0)

    def test_urgent_queue_serves_big_positions_first(self):
        t = 1000.0
        self.L.apply_state("0xdust", _iso_long((50_000, 49_900, 0.1)), t)    # $5k
        self.L.apply_state("0xbig", _iso_long((50_000, 49_890, 10.0)), t)    # $500k
        self.L.scan("BTC", 50_000, t + 1)
        self.L.scan("BTC", 49_850, t + 3)
        self.assertEqual(self.L.pop_urgent(t + 10), "0xbig")
        self.assertEqual(self.L.pop_urgent(t + 10), "0xdust")
        self.assertIsNone(self.L.pop_urgent(t + 10))

    def test_crossing_refuted_is_removed_and_muted(self):
        t = 1000.0
        st = _iso_long((50_000, 49_900, 2.0))
        self.L.apply_state("0x1", st, t)
        self.L.scan("BTC", 50_000, t + 1)
        self.L.scan("BTC", 49_850, t + 3)
        self.L.apply_state("0x1", st, t + 6)                   # still there, same size
        self.assertEqual(self.L.counters["cross_refuted"], 1)
        self.assertEqual(self.L.swept("BTC", "long", 300, t + 6), 0.0)
        self.assertEqual(self.L.scan("BTC", 49_850, t + 8).n_crossed_new, 0)   # muted
        self.L.scan("BTC", 50_100, t + 10)                     # retreats > 20 bps → re-armed
        self.assertEqual(self.L.scan("BTC", 49_850, t + 12).n_crossed_new, 1)

    def test_partial_liquidation_counts_the_cut(self):
        t = 1000.0
        self.L.apply_state("0x1", _iso_long((50_000, 49_900, 10.0)), t)
        self.L.scan("BTC", 50_000, t + 1)
        self.L.scan("BTC", 49_800, t + 3)
        self.L.apply_state("0x1", _iso_long((49_800, 49_750, 8.0)), t + 6)   # venue sliced 20%
        self.assertAlmostEqual(
            self.L.swept("BTC", "long", 300, t + 6, confirmed_only=True), 0.2 * 10.0 * 49_800)

    def test_crossings_learned_late_do_not_count(self):
        t = 1000.0
        self.L.apply_state("0x1", _iso_long((50_000, 49_900, 2.0)), t)
        # first scan ever is already through the level: we cannot know when it happened
        sc = self.L.scan("BTC", 49_000, t + 500)
        self.assertEqual(sc.n_crossed_new, 1)
        self.assertEqual(self.L.swept("BTC", "long", 900, t + 500), 0.0)
        self.assertEqual(self.L.counters["cross_stale"], 1)
        # a gap between scans longer than live_cross_gap_s is the same situation
        self.L.apply_state("0x2", _iso_long((49_000, 48_900, 2.0)), t + 501)
        self.L.scan("BTC", 49_000, t + 502)
        self.L.scan("BTC", 48_800, t + 600)
        self.assertEqual(self.L.swept("BTC", "long", 900, t + 600), 0.0)

    def test_old_snapshots_leave_fuel_but_stay_in_coverage(self):
        t = 1000.0
        self.L.apply_state("0x1", _iso_long((50_000, 49_900, 1.0)), t)
        sc = self.L.scan("BTC", 50_000, t + self.L.fresh_age_s + 5)
        self.assertEqual(sc.fuel_dn[-1], 0.0)
        self.assertEqual(sc.long_sz, 1.0)
        sc = self.L.scan("BTC", 50_000, t + self.L.coverage_age_s + 5)
        self.assertEqual(sc.long_sz, 0.0)

    def test_forced_fill_join(self):
        t = 1000.0
        self.L.apply_state("0x1", _iso_long((50_000, 49_900, 2.0)), t)
        self.L.scan("BTC", 49_950, t + 1)                      # 10 bps from its level
        self.L.on_taker_fill("0x1", "BTC", taker_is_buy=True, notional=5e4, ts=t + 2)   # adds: ignore
        self.L.on_taker_fill("0x1", "BTC", taker_is_buy=False, notional=5e4, ts=t + 2)  # reduces
        self.L.on_taker_fill("0x9", "BTC", taker_is_buy=False, notional=5e4, ts=t + 2)  # unknown
        self.assertEqual(self.L.forced_fills("BTC", "long", 300, t + 3), 5e4)

    def test_persistence_roundtrip(self):
        t = time.time()
        self.L.apply_state("0x1", _iso_long((50_000, 49_900, 2.0)), t)
        blob = json.loads(json.dumps(self.L.to_dict()))
        L2 = PositionLedger(["BTC", "ETH"])
        self.assertEqual(L2.load_dict(blob), 1)
        sc = L2.scan("BTC", 50_000, t + 1)
        self.assertEqual(sc.fuel_dn[0], 100_000.0)
        self.assertEqual(L2.load_dict({"v": 99}), 0)


class PollerTests(unittest.TestCase):
    def test_interval_shrinks_with_distance(self):
        ds = [0.003, 0.008, 0.015, 0.04, 0.08, 0.3]
        ivs = [refresh_interval_s(d, 1e6, 0.0, True) for d in ds]
        self.assertEqual(ivs, sorted(ivs))
        self.assertEqual(ivs[0], 15.0)
        self.assertGreater(refresh_interval_s(0.003, 5_000, 0.0, True), 15.0)     # dust
        self.assertEqual(refresh_interval_s(0.3, 1e6, 5e5, True), 900.0)          # traded since
        self.assertEqual(refresh_interval_s(None, 0.0, 0.0, False), 43_200.0)

    def test_parse_leaderboard(self):
        def row(c, av, vlm=None):
            perf = (b', "windowPerformances": [["day", {"pnl": "1", "roi": "0.1", "vlm": "%s"}],'
                    b' ["week", {"pnl": "1", "roi": "0.1", "vlm": "999999999"}]]' % vlm) if vlm else b""
            return b'{"ethAddress": "0x' + c * 40 + b'", "accountValue": "' + av + b'"' + perf + b"}"
        blob = (b'{"leaderboardRows":[' + row(b"A", b"250000.5") + b"," + row(b"b", b"9000")
                + b"," + row(b"c", b"990000", b"0") + b"," + row(b"d", b"3000", b"4000000")
                + b"," + row(b"e", b"3000", b"100000") + b"]}")
        rows = parse_leaderboard(blob, 10_000, 10)
        # idle small accounts are dropped; a small account that traded $4M today
        # qualifies and outranks idle rich ones: hint = max(value, day volume)
        # (week volume ignored)
        self.assertEqual(rows, [("0x" + "d" * 40, 4_000_000.0), ("0x" + "c" * 40, 990000.0),
                                ("0x" + "a" * 40, 250000.5)])
        self.assertEqual(len(parse_leaderboard(blob, 10_000, 1)), 1)
        self.assertEqual(parse_leaderboard(b"not json at all", 0, 10), [])

    def test_plan_prefers_overdue_hot_accounts_then_richest_unseen(self):
        async def go():
            L = PositionLedger(["BTC", "ETH"])
            p = LedgerPoller(L, "http://x", mark_fn=lambda s: 50_000.0 if s == "BTC" else None)
            now = time.time()
            L.apply_state("0xhot", _iso_long((50_000, 49_900, 2.0)), now - 100)   # 20 bps, 100s old
            L.apply_state("0xfar", _iso_long((50_000, 30_000, 2.0)), now - 100)   # 40% away
            for i in range(5):
                p.add_address("0x" + f"{i:040x}", hint_usd=1000.0 * (i + 1))
            plan = p.plan(3, now)
            self.assertEqual(plan[0], "0xhot")
            self.assertNotIn("0xfar", plan)
            self.assertEqual(plan[1:], ["0x" + f"{4:040x}", "0x" + f"{3:040x}"])
            await p.aclose()
        asyncio.run(go())

    def test_sweep_rate_only_during_cold_start_and_never_above_the_ip_budget(self):
        async def go():
            p = LedgerPoller(PositionLedger(["BTC"]), "http://x", mark_fn=lambda s: None,
                             rate_per_s=4.0, sweep_rate_per_s=7.0, sweep_grace_s=60.0)
            now = p.started_ts
            for i in range(200):
                p.add_address("0x" + f"{i:040x}", 1.0)
            self.assertEqual(p.current_rate(now + 5), 4.0)         # grace after boot
            self.assertEqual(p.current_rate(now + 61), 7.0)        # backlog → sweep
            p._slow_until = now + 600                              # a 429 happened
            self.assertEqual(p.current_rate(now + 61), 2.0)
            p._slow_until = 0.0
            p._unpolled.clear()                                    # backlog gone → steady
            self.assertEqual(p.current_rate(now + 61), 4.0)
            self.assertEqual(p.stats()["sweep_eta_min"], 0.0)
            # config cannot plan past the per-IP ceiling (10 req/s = 1200 weight/min)
            q = LedgerPoller(PositionLedger(["BTC"]), "http://x", mark_fn=lambda s: None,
                             rate_per_s=50.0, sweep_rate_per_s=100.0)
            self.assertLessEqual(q.sweep_rate_per_s * 120, 1200)
            self.assertLessEqual(q.rate_per_s * 120, 1200)
            await p.aclose()
            await q.aclose()
        asyncio.run(go())

    def test_state_ranked_by_an_older_formula_forces_a_reseed(self):
        async def go():
            with tempfile.TemporaryDirectory() as d:
                path = os.path.join(d, "state.json")
                p = LedgerPoller(PositionLedger(["BTC"]), "http://x", mark_fn=lambda s: None,
                                 state_path=path)
                p._last_seed_ts = time.time()
                p.save_state()
                p2 = LedgerPoller(PositionLedger(["BTC"]), "http://x", mark_fn=lambda s: None,
                                  state_path=path)
                p2.load_state()
                self.assertGreater(p2._last_seed_ts, 0.0)          # same version: keep
                blob = json.load(open(path))
                blob["seed_v"] = 1
                json.dump(blob, open(path, "w"))
                p3 = LedgerPoller(PositionLedger(["BTC"]), "http://x", mark_fn=lambda s: None,
                                  state_path=path)
                p3.load_state()
                self.assertEqual(p3._last_seed_ts, 0.0)            # older ranking: re-seed
                for x in (p, p2, p3):
                    await x.aclose()
        asyncio.run(go())

    def test_throttle_backoff_escalates_once_per_burst(self):
        async def go():
            p = LedgerPoller(PositionLedger(["BTC"]), "http://x", mark_fn=lambda s: None)
            for _ in range(4):                 # four in-flight requests all come back 429
                p._on_throttle()
            self.assertEqual(p._backoff_s, 5.0)
            self.assertEqual(p.counters["throttled"], 4)
            p._backoff_until = 0.0             # pause served; the next 429 doubles it
            p._on_throttle()
            self.assertEqual(p._backoff_s, 10.0)
            await p.aclose()
        asyncio.run(go())

    def test_trade_feed_discovery_and_state_file(self):
        async def go():
            with tempfile.TemporaryDirectory() as d:
                path = os.path.join(d, "state.json")
                L = PositionLedger(["BTC", "ETH"])
                p = LedgerPoller(L, "http://x", mark_fn=lambda s: None,
                                 discover_min_usd=5_000, state_path=path)
                b, s_ = "0x" + "1" * 40, "0x" + "2" * 40
                p.observe_trade("BTC", 1.0, 50_000, 0.05, "buy", [b, s_])      # $2.5k each
                self.assertEqual(len(p._unpolled), 0)
                p.observe_trade("BTC", 2.0, 50_000, 0.06, "sell", [b.upper().replace("X", "x"), s_])
                self.assertEqual(set(p._unpolled), {b, s_})
                p.observe_trade("BTC", 3.0, 50_000, 1.0, "buy", ["bad", None])  # ignored
                p.observe_trade("BTC", 3.0, 50_000, 1.0, "buy", None)
                L.apply_state("0x" + "3" * 40, _iso_long((50_000, 49_900, 2.0)), time.time())
                p.save_state()
                L2 = PositionLedger(["BTC", "ETH"])
                p2 = LedgerPoller(L2, "http://x", mark_fn=lambda s: None, state_path=path)
                self.assertEqual(p2.load_state(), 1)
                self.assertEqual(set(p2._unpolled), {b, s_})
                await p.aclose()
                await p2.aclose()
        asyncio.run(go())


def _row(**kw):
    base = {
        "ledger_lag_s": 1.0, "v5_med": 1_000_000.0, "sigma_5m": 0.002236, "ret_300": 0.0,
        "cov_long": 0.6, "cov_short": 0.6,
        "last_sweep_age_dn": None, "last_sweep_age_up": None,
    }
    for side in ("dn", "up"):
        for b in (25, 50, 100, 200, 500):
            base[f"fuel_{side}_{b}"] = 0.0
        for w in (60, 300, 900):
            base[f"swept_{side}_{w}"] = 0.0
    base.update(kw)
    return base


class DecideTests(unittest.TestCase):
    P = LiqMapParams()
    # sigma_5m = 22.4 bps → 1.5 sigma = 33.5 bps

    def test_exhaustion_long_after_long_flush(self):
        d, why = decide(_row(swept_dn_300=400_000, ret_300=-0.006, fuel_dn_100=50_000,
                             last_sweep_age_dn=40.0), self.P)
        self.assertEqual((d.kind, d.direction, why), ("exhaustion", +1, "exhaustion"))
        self.assertTrue(0.75 <= d.strength <= 1.0)

    def test_exhaustion_short_after_squeeze(self):
        d, _ = decide(_row(swept_up_300=400_000, ret_300=+0.006, last_sweep_age_up=40.0), self.P)
        self.assertEqual((d.kind, d.direction), ("exhaustion", -1))

    def test_no_fade_into_remaining_fuel(self):
        d, why = decide(_row(swept_dn_300=400_000, ret_300=-0.006, fuel_dn_100=300_000,
                             last_sweep_age_dn=40.0), self.P)
        self.assertIsNone(d)
        self.assertEqual(why, "fuel_left")

    def test_no_fade_while_crossings_continue(self):
        d, why = decide(_row(swept_dn_300=400_000, ret_300=-0.006, last_sweep_age_dn=5.0), self.P)
        self.assertIsNone(d)
        self.assertEqual(why, "still_sweeping")

    def test_gates(self):
        ok = dict(swept_dn_300=400_000, ret_300=-0.006, last_sweep_age_dn=40.0)
        self.assertEqual(decide(_row(**ok, cov_long=0.1), self.P)[1], "low_coverage")
        self.assertEqual(decide(_row(**ok, cov_long=None), self.P)[1], "low_coverage")
        self.assertEqual(decide(_row(**ok, ledger_lag_s=120.0), self.P)[1], "ledger_lag")
        self.assertEqual(decide(_row(**(ok | {"ret_300": -0.001})), self.P)[1], "no_displacement")
        self.assertEqual(decide(_row(**(ok | {"swept_dn_300": 100_000})), self.P)[1], "sweep_small")
        self.assertEqual(decide(_row(**ok, v5_med=0.0), self.P)[1], "no_market_stats")
        self.assertEqual(decide(None, self.P)[1], "no_ledger")
        self.assertEqual(decide(_row(), self.P)[1], "quiet")
        # the displacement must be TOWARD the swept side
        self.assertIsNone(decide(_row(**(ok | {"ret_300": +0.006})), self.P)[0])

    def test_ignition_needs_live_crossings_and_fuel(self):
        row = _row(fuel_dn_50=800_000, fuel_dn_100=900_000, ret_300=-0.004,
                   swept_dn_300=60_000, last_sweep_age_dn=10.0)
        d, _ = decide(row, self.P)
        self.assertEqual((d.kind, d.direction), ("ignition", -1))
        self.assertIsNone(decide(row | {"last_sweep_age_dn": None}, self.P)[0])   # nothing crossed yet
        self.assertIsNone(decide(row | {"ret_300": +0.004}, self.P)[0])           # moving away

    def test_absolute_floor_on_thin_symbols(self):
        thin = dict(v5_med=20_000.0, ret_300=-0.006, last_sweep_age_dn=40.0)
        self.assertEqual(decide(_row(**thin, swept_dn_300=30_000), self.P)[1], "sweep_small")
        self.assertIsNotNone(decide(_row(**thin, swept_dn_300=60_000), self.P)[0])


class _FakeDB:
    def __init__(self):
        self.events: dict[int, dict] = {}
        self.snapshots: list[tuple] = []

    async def liqmap_insert_event(self, **kw):
        eid = len(self.events) + 1
        self.events[eid] = dict(kw)
        return eid

    async def liqmap_update_event(self, event_id, **cols):
        self.events[event_id].update(cols)

    async def liqmap_insert_snapshots(self, rows):
        self.snapshots += rows

    async def liqmap_prune_snapshots(self, before_ts):
        pass


def _market(now: float, px_path: list[float]) -> MarketState:
    """Real MarketState: 300 5m bars of volume, then 1m bars following px_path."""
    ms = MarketState(["BTC"], candle_timeframes=["1m", "5m", "15m", "1h"])
    t5 = int(now) - int(now) % 300 - 300 * 300
    ms.candles_store.ingest_rest_candles("BTC", "5m", [
        Candle(ts=t5 + i * 300, open=50_000, high=50_060, low=49_940,
               close=50_000 + (50 if i % 2 else -50), volume=20.0)
        for i in range(300)])            # $1M per 5m bar, ±20 bps chop → sigma_5m ≈ 25 bps
    t1 = int(now) - int(now) % 60 - 60 * (len(px_path) - 1)
    bars, prev = [], px_path[0]
    for i, px in enumerate(px_path):
        bars.append(Candle(ts=t1 + i * 60, open=prev, high=max(prev, px), low=min(prev, px),
                           close=px, volume=4.0))
        prev = px
    ms.candles_store.ingest_rest_candles("BTC", "1m", bars)
    return ms


class LiveSignalTests(unittest.TestCase):
    def _setup(self, now):
        # 70 quiet minutes (±5 bps chop), then a 60 bps drop over the last 5 bars
        path = [50_000 + (25 if i % 2 else -25) for i in range(65)]
        path += [49_940, 49_880, 49_820, 49_760, 49_700]
        ms = _market(now, path)
        ms.position_ledger = PositionLedger(["BTC"])
        ms.ingest_book_snapshot("BTC", [(49_699, 5.0)], [(49_701, 5.0)], now)
        return ms

    def test_end_to_end_fade_event_cooldown_and_shadow_markouts(self):
        async def go():
            now = time.time()
            ms = self._setup(now)
            L = ms.position_ledger
            sig = LiqMap(LiqMapParams())
            db = _FakeDB()
            shadow = LiqMapShadow(db, sig, ["BTC"], snapshot_interval_s=30.0)

            # 40 BTC of longs with levels just under 49,800; ledger sees 60% of OI
            L.apply_state("0x1", _iso_long((49_900, 49_790, 30.0)), now - 60)
            L.apply_state("0x2", _iso_long((49_900, 49_780, 10.0)), now - 60)
            L.apply_state("0x3", _iso_long((49_900, 40_000, 20.0)), now - 60)
            L.apply_state("0x4", _state(1e7, 1e4, [
                _leg("BTC", -60.0, 49_900, 40, 70_000, lev_type="isolated")]), now - 60)
            ms.ingest_ctx("BTC", mark_px=49_850.0, oracle_px=49_850.0, open_interest=100.0,
                          ts=now - 45)
            ms.ingest_ctx("BTC", mark_px=49_700.0, oracle_px=49_720.0, open_interest=100.0,
                          ts=now - 40)                       # both levels crossed here
            self.assertAlmostEqual(L.swept("BTC", "long", 300, now - 39), 40.0 * 49_700)
            # the poller re-checks both accounts ~2s later: positions are gone
            self.assertEqual(L.pop_urgent(now - 37), "0x1")
            self.assertEqual(L.pop_urgent(now - 37), "0x2")
            L.apply_state("0x1", _state(0, 0, []), now - 37)
            L.apply_state("0x2", _state(0, 0, []), now - 37)
            # the exchange's open interest drops by what was liquidated
            ms.ingest_ctx("BTC", mark_px=49_700.0, oracle_px=49_720.0, open_interest=60.0,
                          ts=now - 36)
            self.assertAlmostEqual(
                L.swept("BTC", "long", 300, now, confirmed_only=True), 40.0 * 49_700)

            fired = await shadow.tick(ms, now - 30)          # only 10s since the crossing
            self.assertEqual(fired, [])
            # (not via compute(): that reads the wall clock, where 40s have passed)
            self.assertEqual(sig._last_reason["BTC"], "still_sweeping")

            fired = await shadow.tick(ms, now)               # 40s quiet → exhaustion
            self.assertEqual(len(fired), 1)
            ev = fired[0]
            self.assertEqual((ev.decision.kind, ev.decision.direction), ("exhaustion", +1))
            self.assertEqual(ev.px0, 49_700.0)
            self.assertEqual(db.events[1]["kind"], "exhaustion")
            self.assertEqual(len(db.snapshots), 2)       # one per 30s tick

            v1 = await sig.compute("BTC", ms)
            v2 = await sig.compute("BTC", ms)                # idempotent: no second event
            self.assertGreaterEqual(v1.value, 0.75)
            self.assertEqual(v1.value, v2.value)
            self.assertEqual(shadow.n_events, 1)
            self.assertEqual(await shadow.tick(ms, now + 5), [])   # cooldown

            # price rebounds 20 bps → markouts are signed in the trade direction
            ms.ingest_book_snapshot("BTC", [(49_798.4, 5.0)], [(49_800.4, 5.0)], now + 60)
            await shadow.tick(ms, now + 61)
            self.assertAlmostEqual(db.events[1]["r60"], 20.0, delta=0.2)
            self.assertEqual(db.events[1]["done"], 0)
            await shadow.tick(ms, now + 3601)
            e = db.events[1]
            self.assertEqual(e["done"], 1)
            self.assertNotIn("r300", e)       # tick was far too late for +300s: left empty
            self.assertAlmostEqual(e["r3600"], 20.0, delta=0.2)
            self.assertGreaterEqual(e["mfe_bps"], 19.8)

            # the signal goes back to zero once hold_s has passed
            sig._last_update["BTC"] = time.time() + 10     # freeze updates
            sig._active["BTC"].ts -= sig.params.hold_s + 1
            self.assertEqual((await sig.compute("BTC", ms)).value, 0.0)
        asyncio.run(go())

    def test_sigma_comes_from_warm_5m_candles(self):
        # no 1m history at all (what the boot prefetch actually delivers):
        # the 5m-based estimate must still be there and be of 5-minute scale
        ms = MarketState(["BTC"], candle_timeframes=["1m", "5m", "15m", "1h"])
        now = time.time()
        t5 = int(now) - int(now) % 300 - 300 * 60
        ms.candles_store.ingest_rest_candles("BTC", "5m", [
            Candle(ts=t5 + i * 300, open=50_000, high=50_060, low=49_940,
                   close=50_000 + (50 if i % 2 else -50), volume=20.0) for i in range(60)])
        sig = LiqMap()
        self.assertAlmostEqual(sig._sigma_5m("BTC", ms, now), 0.0025, delta=0.0002)
        self.assertEqual(LiqMap()._sigma_5m("BTC", MarketState(["BTC"]), now), 0.0)
        # a feed gap (the buffer fills it with flat zero-volume bars) must not
        # drag the estimate toward zero
        ms.ingest_trade("BTC", t5 + 300 * 60 + 300 * 40, 50_050.0, 0.1, "buy")
        ms.ingest_trade("BTC", t5 + 300 * 60 + 300 * 41, 50_050.0, 0.1, "buy")
        self.assertAlmostEqual(LiqMap()._sigma_5m("BTC", ms, now), 0.0025, delta=0.0004)

    def test_signal_is_inert_without_a_ledger(self):
        async def go():
            ms = _market(time.time(), [50_000.0] * 70)
            v = await LiqMap().compute("BTC", ms)
            self.assertEqual((v.value, v.meta["reason"]), (0.0, "no_ledger"))
        asyncio.run(go())

    def test_ignition_is_shadow_only_by_default(self):
        async def go():
            now = time.time()
            ms = self._setup(now)
            L = ms.position_ledger
            L.apply_state("0x1", _iso_long((49_900, 49_790, 2.0)), now - 60)      # falls first
            L.apply_state("0x2", _iso_long((49_900, 49_600, 30.0)), now - 60)     # 20 bps ahead
            L.apply_state("0x4", _state(1e7, 1e4, [
                _leg("BTC", -60.0, 49_900, 40, 70_000, lev_type="isolated")]), now - 60)
            ms.ingest_ctx("BTC", mark_px=49_850.0, oracle_px=49_850.0, open_interest=50.0, ts=now - 12)
            ms.ingest_ctx("BTC", mark_px=49_700.0, oracle_px=49_700.0, open_interest=50.0, ts=now - 10)
            sig = LiqMap(LiqMapParams())
            ev = sig.update("BTC", ms, now)
            self.assertEqual((ev.decision.kind, ev.decision.direction), ("ignition", -1))
            v = await sig.compute("BTC", ms)
            self.assertEqual((v.value, v.meta["reason"]), (0.0, "ignition_shadow_only"))
            sig.trade_ignition = True
            self.assertLessEqual((await sig.compute("BTC", ms)).value, -0.75)
        asyncio.run(go())


class StudyTests(unittest.TestCase):
    """Replay harness on a scripted tape: quiet → flush with burnt levels →
    rebound; plus one displacement the ledger has nothing to say about."""

    def _db(self, path):
        import sqlite3
        from pathlib import Path
        con = sqlite3.connect(path)
        con.executescript(Path("src/storage/schema.sql").read_text())
        t0 = 1_800_000_000
        rows = []
        for i in range(480):                       # 4h of 30s rows
            ts = t0 + 30 * i
            mid, extra = 50_000.0, {}
            if 120 <= i < 130:                     # flush: -60 bps in 5 min
                mid = 50_000.0 * (1 - 0.0006 * (i - 119))
                extra = {"ret_300": -0.0006 * min(i - 119, 10)}
            elif 130 <= i < 190:                   # rebound: +30 bps over 30 min
                mid = 50_000.0 * (1 - 0.006) * (1 + 0.00005 * (i - 129))
            elif i >= 190:
                mid = 50_000.0 * (1 - 0.006) * 1.003
            if 122 <= i <= 140:
                extra |= {"swept_dn_300": 400_000.0, "swept_dn_900": 400_000.0}
            if i == 131:                           # crossings paused 40s ago
                extra |= {"ret_300": -0.006, "last_sweep_age_dn": 40.0}
            if i == 300:                           # ledger-blind displacement
                extra |= {"ret_300": +0.005}
            rows.append((ts, "BTC", mid, mid, json.dumps(_row(**extra))))
        con.executemany("INSERT INTO liqmap_snapshots VALUES (?,?,?,?,?)", rows)
        # one live event whose markouts were lost (process restart) → refilled from snapshots
        con.execute("INSERT INTO liqmap_events (ts, symbol, kind, direction, strength, px0, row) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (t0 + 30 * 131, "BTC", "exhaustion", 1, 0.8, rows[131][3], "{}"))
        con.commit()
        con.close()
        return t0

    def test_replay_control_and_report(self):
        import contextlib
        import io
        import sys
        from src.backtest import liqmap_study as st
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.db")
            t0 = self._db(path)
            series, live = st.load(path)
            self.assertEqual(len(series["BTC"].rows), 480)

            ev, reasons = st.replay(series, LiqMapParams())
            self.assertEqual([(e.kind, e.direction, e.ts) for e in ev],
                             [("exhaustion", 1, t0 + 30 * 131)])
            self.assertAlmostEqual(ev[0].r[1800], 29.0, delta=1.5)
            self.assertIn("still_sweeping", reasons)

            # tighter threshold → the same tape yields nothing
            self.assertEqual(st.replay(series, LiqMapParams(sweep_min_usd=1e6))[0], [])

            ctrl = st.control(series, LiqMapParams())
            self.assertEqual({e.direction for e in ctrl}, {1, -1})   # fades both displacements

            st.fill_markouts(live, series)
            self.assertAlmostEqual(live[0].r[1800], ev[0].r[1800], places=6)
            net = st.stat(live, 1800, cost_bps=7.3)
            self.assertAlmostEqual(net.mean, live[0].r[1800] - 7.3, places=6)
            late = st.stat(live, 1800, cost_bps=0.0, late=True)
            self.assertAlmostEqual(late.mean, live[0].r[1800] - live[0].r[60], places=6)

            buf, argv = io.StringIO(), sys.argv
            try:
                sys.argv = ["liqmap_study", "--db", path]
                with contextlib.redirect_stdout(buf):
                    st.main()
            finally:
                sys.argv = argv
            out = buf.getvalue()
            for needle in ("LEDGER HEALTH", "LIVE EVENTS", "REPLAY", "CONTROL", "VERDICT",
                           "K3 edge          PENDING"):
                self.assertIn(needle, out)

    def test_stored_rows_are_compact_and_still_decidable(self):
        from src.strategy.liqmap_shadow import _compact
        full = _row(swept_dn_300=400_000.0, ret_300=-0.006, fuel_dn_100=50_000.0,
                    last_sweep_age_dn=40.0, ts=123.0, ledger_ts=122.0)
        stored = json.loads(json.dumps(_compact(full)))
        self.assertNotIn("fuel_up_25", stored)          # sparse zeros are dropped
        self.assertNotIn("last_sweep_age_up", stored)   # nulls too
        self.assertNotIn("ts", stored)
        self.assertEqual(stored["ret_300"], -0.006)
        quiet = json.loads(json.dumps(_compact(_row())))
        self.assertEqual(quiet["ret_300"], 0.0)         # a real zero that must survive
        self.assertLess(len(json.dumps(quiet)), 0.5 * len(json.dumps(_row())))
        # the stored form decides exactly like the live row
        self.assertEqual(decide(stored, LiqMapParams())[1], decide(full, LiqMapParams())[1])
        self.assertEqual(decide(stored, LiqMapParams())[1], "exhaustion")
        self.assertEqual(decide(quiet, LiqMapParams())[1], "quiet")

    def test_recording_gap_gives_no_price(self):
        from src.backtest.liqmap_study import Series
        s = Series()
        s.ts, s.mid = [0.0, 30.0, 600.0], [100.0, 100.0, 101.0]
        self.assertIsNone(s.markout(0.0, 100.0, 1, 60))         # next row is 9 min late
        self.assertAlmostEqual(s.markout(0.0, 100.0, 1, 600), 100.0)
        self.assertIsNone(s.markout(0.0, 100.0, 1, 3600))       # beyond the recording


if __name__ == "__main__":
    unittest.main()
