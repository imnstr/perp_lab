"""Tests for the trend rule, its simulator and the paper book.

    python -m unittest tests.test_trend -v
"""
from __future__ import annotations

import asyncio
import json
import unittest

import numpy as np
import pandas as pd

from src.strategy.trend_book import DAY_MS, TrendBook
from src.strategy.trend_core import TrendParams, apply_band, run_trend, trend_targets


def _closes(n_days=200, seed=3, coins=("A", "B", "C")):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n_days, freq="D", tz="UTC")
    drift = {"A": 0.004, "B": -0.004, "C": 0.0}
    data = {c: 100 * np.exp(np.cumsum(rng.normal(drift.get(c, 0.0), 0.03, n_days))) for c in coins}
    return pd.DataFrame(data, index=idx)


class RuleTests(unittest.TestCase):
    P = TrendParams()

    def test_direction_and_equal_risk_sizing(self):
        close = _closes()
        w = trend_targets(close, self.P)
        last = w.iloc[-1]
        ret = close.pct_change()
        vol = ret.rolling(30).std().iloc[-1] * np.sqrt(365)
        for c in close.columns:
            sign = np.sign(close[c].iloc[-1] / close[c].iloc[-29] - 1)
            size = min(self.P.slot_vol / vol[c], self.P.max_slot_leverage) / 3
            self.assertAlmostEqual(last[c], sign * size, places=10)
        self.assertTrue((w.iloc[:28] == 0).all().all())          # no signal before 28 days exist

    def test_slots_shrink_only_with_coins_that_have_a_signal(self):
        close = _closes()
        close.loc[close.index[:150], "C"] = np.nan              # C lists late
        w = trend_targets(close, self.P)
        vol_a = close["A"].pct_change().rolling(30).std() * np.sqrt(365)
        t = close.index[100]
        self.assertAlmostEqual(abs(w.loc[t, "A"]),
                               min(self.P.slot_vol / vol_a[t], self.P.max_slot_leverage) / 2)
        self.assertEqual(w.loc[t, "C"], 0.0)

    def test_no_lookahead(self):
        close = _closes()
        w1 = trend_targets(close, self.P)
        c2 = close.copy()
        c2.iloc[151:] *= 5.0
        pd.testing.assert_frame_equal(w1.iloc[:151], trend_targets(c2, self.P).iloc[:151])

    def test_band(self):
        tgt = np.array([0.30, 0.30, 0.30, -0.30, 0.30, 0.00, 0.0])
        held = np.array([0.28, 0.20, 0.00, 0.30, 0.37, 0.20, 0.0])
        out = apply_band(tgt, held, 0.25)
        np.testing.assert_allclose(out, [0.28,      # inside the band → untouched
                                         0.30,      # 33% away → resized
                                         0.30,      # flat → opened
                                         -0.30,     # direction flipped
                                         0.37,      # drifted 23% above target → still untouched
                                         0.00,      # target gone → closed
                                         0.0])


class SimulatorTests(unittest.TestCase):
    def test_timing_cost_funding_and_compounding(self):
        idx = pd.date_range("2025-01-01", periods=5, freq="D", tz="UTC")
        close = pd.DataFrame({"A": [100.0, 100, 110, 121, 121]}, index=idx)
        # force a known target: +1.0 from day 1 on
        import src.strategy.trend_core as tc
        orig = tc.trend_targets
        tc.trend_targets = lambda c, p: pd.DataFrame({"A": [0.0, 1.0, 1.0, 1.0, 1.0]}, index=idx)
        try:
            fund = pd.DataFrame({"A": [0.0, 0.0, 0.001, 0.0, 0.0]}, index=idx)
            d = run_trend(close, fund, TrendParams(band=0.25), fee_bps=10.0)
        finally:
            tc.trend_targets = orig
        self.assertEqual(d["net"].iloc[0], 0.0)
        self.assertAlmostEqual(d["cost"].iloc[1], -0.001)              # open 1.0x at 10 bps
        # decided at the close of day 1 (1.0 of pre-fee equity bought, fee then
        # paid), so day 2's +10% is the first return earned
        eq1 = 1 - 0.001
        self.assertAlmostEqual(d["gross"].iloc[2], 0.10 / eq1, places=9)
        self.assertAlmostEqual(d["funding"].iloc[2], -0.001 / eq1, places=9)   # long pays +0.1%
        # inside the band → no trade on day 2; the position drifted to 1.1
        self.assertEqual(d["turnover"].iloc[2], 0.0)
        eq2 = eq1 + 0.10 - 0.001
        self.assertAlmostEqual(d["gross"].iloc[3], (1.1 * 0.10) / eq2, places=9)

    def test_delay_and_wipeout(self):
        close = _closes(120)
        p = TrendParams()
        d0 = run_trend(close, None, p)
        d1 = run_trend(close, None, p, lag_days=1)
        first0 = d0["turnover"].to_numpy().nonzero()[0][0]
        first1 = d1["turnover"].to_numpy().nonzero()[0][0]
        self.assertEqual(first1, first0 + 1)
        # a short squeezed 5x in a day at 1.5x leverage loses everything and stays flat
        idx = pd.date_range("2025-01-01", periods=70, freq="D", tz="UTC")
        px = np.concatenate([np.linspace(100, 60, 60), [300.0], np.full(9, 300.0)])
        d = run_trend(pd.DataFrame({"A": px}, index=idx), None, TrendParams(max_slot_leverage=1.5))
        self.assertEqual(d["net"].iloc[60], -1.0)
        self.assertTrue((d["net"].iloc[61:] == 0).all())

    def test_funding_assumption_only_fills_missing_days(self):
        close = _closes(120)
        fund = pd.DataFrame(np.nan, index=close.index, columns=close.columns)
        fund.iloc[100:] = 0.0
        a = run_trend(close, fund, TrendParams(), assumed_funding_apr=0.365)
        self.assertTrue((a["funding"].iloc[101:] == 0).all())
        self.assertNotEqual(a["funding"].iloc[40:100].abs().sum(), 0.0)


# ─── paper book ──────────────────────────────────────────────────────────

class _Ctx:
    def __init__(self, funding):
        self.funding = funding


class _CtxStore:
    def __init__(self):
        self.rates: dict[str, float] = {}

    def last(self, coin):
        return _Ctx(self.rates[coin]) if coin in self.rates else None


class _Market:
    def __init__(self):
        self.px: dict[str, float] = {}
        self.ctx_store = _CtxStore()

    def mid(self, coin):
        return self.px.get(coin)

    def last_price(self, coin):
        return self.px.get(coin)


class _DB:
    def __init__(self):
        self.trades, self.snaps, self.state, self.pos = [], [], None, []

    async def trend_record_trades(self, trades):
        self.trades += trades

    async def trend_snapshot(self, **kw):
        self.snaps.append(kw)

    async def trend_save_state(self, state_json, positions):
        self.state, self.pos = state_json, list(positions)

    async def trend_load_state(self):
        return self.state, list(self.pos)


class _Resp:
    def __init__(self, rows):
        self._rows = rows

    def raise_for_status(self):
        pass

    def json(self):
        return self._rows


class _Venue:
    """Serves daily candles like the venue: everything up to `today` is
    complete, `today` itself is the forming bar and is still returned."""

    def __init__(self, close: pd.DataFrame):
        self.close = close
        self.today = 0                       # index of the forming bar
        self.calls = 0

    async def post(self, url, json=None):
        self.calls += 1
        req = json["req"]
        t_ms = [int(ts.timestamp() * 1000) for ts in self.close.index]
        rows = [{"t": t, "c": str(self.close[req["coin"]].iloc[i])}
                for i, t in enumerate(t_ms)
                if i <= self.today and req["startTime"] <= t <= req["endTime"]]
        return _Resp(rows)

    async def aclose(self):
        pass


class BookTests(unittest.TestCase):
    def _book(self, close, **kw):
        venue, ms, db = _Venue(close), _Market(), _DB()
        args = dict(equity_usd=1000.0, fee_bps=5.0, min_trade_usd=0.0)
        args.update(kw)
        book = TrendBook(db, ms, list(close.columns), "http://x", TrendParams(),
                         client=venue, **args)
        return book, venue, ms, db

    def test_fill_accounting(self):
        book, _, ms, _ = self._book(_closes(40))
        ms.px = {"A": 100.0}
        book._fill("A", +2.0, 100.0, "t")              # long 2 @ 100
        book._fill("A", +2.0, 110.0, "t")              # add → avg 105
        self.assertAlmostEqual(book.positions["A"].avg_px, 105.0)
        book._fill("A", -1.0, 115.0, "t")              # reduce: +10 realised
        self.assertAlmostEqual(book.realized, 10.0)
        book._fill("A", -5.0, 95.0, "t")               # close 3 (-30) and flip to short 2 @ 95
        self.assertAlmostEqual(book.realized, 10.0 - 30.0)
        self.assertAlmostEqual(book.positions["A"].units, -2.0)
        self.assertEqual(book.positions["A"].avg_px, 95.0)
        ms.px["A"] = 90.0
        fees = (200 + 220 + 115 + 475) * 5e-4
        self.assertAlmostEqual(book.fees, fees)
        self.assertAlmostEqual(book.equity(), 1000 - 20 + 10 - fees)   # +10 unrealised on the short
        book._fill("A", +2.0, 90.0, "t")
        self.assertNotIn("A", book.positions)

    def test_paper_book_reproduces_the_backtest(self):
        """Drive the live book one venue-day at a time and compare its equity
        with run_trend on the same closes. Same rule, same costs → same P&L."""
        async def go():
            close = _closes(160)
            p = TrendParams()
            book, venue, ms, db = self._book(close)
            start = p.lookback_days + 5
            for day in range(start, len(close) - 1):
                venue.today = day + 1                                  # bar `day` just completed
                ms.px = {c: float(close[c].iloc[day]) for c in close.columns}   # trade at that close
                panel_day = int(close.index[day].timestamp() * 1000)
                res = await book._completed_panel(close.index[day + 1].timestamp() + 600)
                self.assertEqual(res[0], panel_day)
                await book.rebalance(res[1], res[0])
            last = len(close) - 2
            ms.px = {c: float(close[c].iloc[last]) for c in close.columns}
            sim = run_trend(close.iloc[:last + 1], None, p, fee_bps=5.0, start=start)
            self.assertEqual(sim["turnover"].iloc[:start].sum(), 0.0)
            want = 1000.0 * (1 + sim["net"]).prod()
            # same rule, same order of operations → the same number
            self.assertAlmostEqual(book.equity(), want, delta=0.01)
            self.assertAlmostEqual(book.fees, 9.6, delta=0.3)
            # every recorded trade is a real one, and there are far fewer than
            # one per coin per day: the band is doing its job
            self.assertTrue(all(t["units"] > 0 for t in db.trades))
            self.assertLess(len(db.trades), 0.5 * 3 * (last - start))
            self.assertGreater(len(db.trades), 5)
        asyncio.run(go())

    def test_acts_once_per_completed_venue_day_even_with_a_skewed_host_clock(self):
        async def go():
            close = _closes(80)
            book, venue, ms, db = self._book(close)
            venue.today = 60
            ms.px = {c: float(close[c].iloc[59]) for c in close.columns}
            # host clock 30 h BEHIND the venue: it believes bar 59 is still forming
            t = close.index[60].timestamp() - 30 * 3600
            await book.tick(t)
            n1 = len(db.trades)
            self.assertGreater(n1, 0)
            self.assertEqual(book.last_day_ms, int(close.index[59].timestamp() * 1000))
            calls = venue.calls
            for k in range(1, 30):                                # hourly ticks, same venue day
                await book.tick(t + 3600 * k)
            self.assertEqual(len(db.trades), n1)
            self.assertEqual(venue.calls - calls, 29)             # one small check each, no refetch
            await book.tick(t + 3600 * 29 + 60)                   # within 10 min of the last check
            self.assertEqual(venue.calls - calls, 29)
            venue.today = 61                                      # venue rolls to the next day
            ms.px = {c: float(close[c].iloc[60]) for c in close.columns}
            await book.tick(t + 3600 * 31)
            self.assertEqual(book.last_day_ms, int(close.index[60].timestamp() * 1000))
        asyncio.run(go())

    def test_small_changes_are_not_traded(self):
        async def go():
            close = _closes(80)
            book, venue, ms, db = self._book(close, min_trade_usd=1e9)
            venue.today = 60
            ms.px = {c: float(close[c].iloc[59]) for c in close.columns}
            await book.tick(close.index[60].timestamp() + 600)
            self.assertEqual(db.trades, [])
            self.assertEqual(book.positions, {})
        asyncio.run(go())

    def test_funding_sign_and_outage_cap(self):
        book, _, ms, _ = self._book(_closes(40))
        ms.px = {"A": 100.0, "B": 50.0}
        ms.ctx_store.rates = {"A": 0.0001, "B": 0.0001}
        book._fill("A", +10.0, 100.0, "t")        # long $1000
        book._fill("B", -10.0, 50.0, "t")         # short $500
        h = 500_000
        book.accrue_funding(h * 3600.0)           # first call only sets the clock
        self.assertEqual(book.funding, 0.0)
        book.accrue_funding((h + 1) * 3600.0 + 5)
        self.assertAlmostEqual(book.funding, -0.10 + 0.05)        # long pays, short receives
        book.accrue_funding((h + 1) * 3600.0 + 900)               # same hour: nothing
        self.assertAlmostEqual(book.funding, -0.05)
        book.accrue_funding((h + 1000) * 3600.0)                  # week-long outage → 24 h at most
        self.assertAlmostEqual(book.funding, -0.05 + 24 * -0.05)

    def test_state_survives_a_restart(self):
        async def go():
            close = _closes(80)
            book, venue, ms, db = self._book(close)
            venue.today = 60
            ms.px = {c: float(close[c].iloc[59]) for c in close.columns}
            t = close.index[60].timestamp() + 600
            await book.tick(t)
            eq = book.equity()
            self.assertEqual(json.loads(db.state)["last_day_ms"], book.last_day_ms)
            book2 = TrendBook(db, ms, list(close.columns), "http://x", TrendParams(),
                              client=venue, equity_usd=1000.0)
            await book2.load()
            self.assertAlmostEqual(book2.equity(), eq, places=6)
            self.assertEqual(set(book2.positions), set(book.positions))
            n = len(db.trades)
            await book2.tick(t + 7200)                            # same venue day → no new trades
            self.assertEqual(len(db.trades), n)
            self.assertEqual(book2.status()["last_day"], str(close.index[59].date()))
        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
