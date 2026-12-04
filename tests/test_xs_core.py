"""Tests for the cross-sectional factor core. Needs pandas/numpy.

    python -m unittest tests.test_xs_core -v
"""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from src.strategy.xs_core import (
    TAKER_FEE_BPS, XsParams, combine, half_spread_bps, rank_weights, run_book,
    signal_carry, signal_momentum, signal_reversal, summarize, universe_mask,
)


def _panel(n_days=120, n_coins=20, seed=1):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n_days, freq="D", tz="UTC")
    cols = [f"C{i:02d}" for i in range(n_coins)]
    rets = rng.normal(0, 0.03, size=(n_days, n_coins))
    close = pd.DataFrame(100 * np.exp(np.cumsum(rets, axis=0)), index=idx, columns=cols)
    usd = pd.DataFrame(rng.uniform(3e6, 5e7, size=(n_days, n_coins)), index=idx, columns=cols)
    funding = pd.DataFrame(rng.normal(0.0003, 0.0006, size=(n_days, n_coins)), index=idx, columns=cols)
    return close, usd, funding


class UniverseTests(unittest.TestCase):
    P = XsParams(min_names=5, top_n=8)

    def test_filters_history_liquidity_and_rank(self):
        close, usd, _ = _panel()
        close.iloc[:100, 0] = np.nan            # C00 lists late
        usd.iloc[:, 1] = 1e5                    # C01 illiquid
        m = universe_mask(close, usd, self.P)
        self.assertFalse(m.iloc[:44].any().any())          # nobody has 45 days yet
        self.assertFalse(m["C00"].any())                   # 20 days of history by the end
        self.assertFalse(m["C01"].any())
        self.assertTrue((m.sum(axis=1).iloc[60:] == 8).all())   # top_n

    def test_flat_when_too_few_names(self):
        close, usd, _ = _panel(n_coins=4)
        self.assertFalse(universe_mask(close, usd, self.P).any().any())

    def test_no_lookahead_through_the_whole_pipeline(self):
        close, usd, fund = _panel()
        p = self.P
        cut = 90

        def weights(c, u, f):
            m = universe_mask(c, u, p) & f.notna()
            s = combine(signal_carry(f, p), signal_momentum(c, p), mask=m)
            return (rank_weights(s, m, p), rank_weights(signal_reversal(c, p), m, p))

        a1, b1 = weights(close, usd, fund)
        c2, u2, f2 = close.copy(), usd.copy(), fund.copy()
        c2.iloc[cut + 1:] *= 3.0                 # rewrite the future
        u2.iloc[cut + 1:] = 1.0
        f2.iloc[cut + 1:] = 0.5
        a2, b2 = weights(c2, u2, f2)
        pd.testing.assert_frame_equal(a1.iloc[:cut + 1], a2.iloc[:cut + 1])
        pd.testing.assert_frame_equal(b1.iloc[:cut + 1], b2.iloc[:cut + 1])


class WeightTests(unittest.TestCase):
    def test_dollar_neutral_gross_one_capped(self):
        close, usd, fund = _panel()
        p = XsParams(min_names=5, top_n=15, max_weight=0.10)
        m = universe_mask(close, usd, p)
        w = rank_weights(signal_momentum(close, p), m, p)
        live = w.abs().sum(axis=1) > 0
        self.assertTrue(live.iloc[70:].all())
        np.testing.assert_allclose(w[live].sum(axis=1), 0.0, atol=1e-12)
        np.testing.assert_allclose(w[live].abs().sum(axis=1), 1.0, atol=1e-12)
        self.assertLessEqual(w.abs().max().max(), 0.10 * 1.25)     # cap, then rescale
        self.assertTrue((w.where(~m, 0.0) == 0).all().all())       # nothing outside the universe

    def test_signal_signs(self):
        close, usd, fund = _panel(n_days=80, n_coins=6)
        p = XsParams()
        fund.iloc[-3:, 0] = -0.01       # C00 pays longs
        fund.iloc[-3:, 1] = +0.01       # C01 charges longs
        car = signal_carry(fund, p).iloc[-1]
        self.assertGreater(car["C00"], car["C01"])
        close.iloc[-1, 2] = close.iloc[-2, 2] * 1.2       # C02 jumped today
        self.assertLess(signal_reversal(close, p).iloc[-1]["C02"], 0)
        # momentum skips the last day: today's jump must not move it
        m1 = signal_momentum(close, p).iloc[-1]["C02"]
        close.iloc[-1, 2] *= 2
        self.assertEqual(m1, signal_momentum(close, p).iloc[-1]["C02"])


class BookTests(unittest.TestCase):
    def _toy(self):
        idx = pd.date_range("2025-01-01", periods=4, freq="D", tz="UTC")
        close = pd.DataFrame({"A": [100, 110, 110, 121.0], "B": [100, 100, 90, 90.0]}, index=idx)
        liq = pd.DataFrame(1e9, index=idx, columns=["A", "B"])          # 0.5 bps tier
        w = pd.DataFrame({"A": [0.5, 0.5, 0.0, 0.0], "B": [-0.5, -0.5, 0.0, 0.0]}, index=idx)
        fund = pd.DataFrame({"A": [0.0, 0.001, 0.0, 0.0], "B": [0.0, -0.002, 0.0, 0.0]}, index=idx)
        return close, liq, w, fund

    def test_pnl_timing_funding_sign_and_costs(self):
        close, liq, w, fund = self._toy()
        d = run_book(w, close, fund, liq).daily
        # weights of day 0 earn day 1's return: +0.5*10% - 0.5*0% ; day 1's earn day 2's: 0 + 0.5*10%
        np.testing.assert_allclose(d["gross"].values, [0.05, 0.05, 0.0, 0.0], atol=1e-12)
        # funding of day 1 hits the weights held from the close of day 0:
        # long A pays 0.1% on 0.5, short B (negative rate) pays 0.2% on 0.5
        np.testing.assert_allclose(d["funding"].values, [-0.0005 - 0.001, 0.0, 0.0, 0.0], atol=1e-12)
        one_way = (TAKER_FEE_BPS + 0.5) / 1e4
        self.assertAlmostEqual(d["cost"].iloc[0], -1.0 * one_way)          # open 1.0 gross
        # day 1: A drifted to 0.55, target 0.5 → trade 0.05; B unchanged
        self.assertAlmostEqual(d["turnover"].iloc[1], 0.05)
        # day 2: close everything; B drifted to -0.45
        self.assertAlmostEqual(d["turnover"].iloc[2], 0.5 + 0.45)
        np.testing.assert_allclose(d["net"], d["gross"] + d["funding"] + d["cost"], atol=1e-15)

    def test_lag_delays_every_decision_by_a_day(self):
        close, liq, w, fund = self._toy()
        d0 = run_book(w, close, None, liq, lag_days=0).daily
        d1 = run_book(w, close, None, liq, lag_days=1).daily
        self.assertEqual(d1["gross"].iloc[0], 0.0)
        np.testing.assert_allclose(d1["gross"].values, [0.0, 0.05, 0.05, 0.0], atol=1e-12)
        self.assertEqual(d0["funding"].abs().sum(), 0.0)

    def test_slower_rebalance_lets_positions_drift_for_free(self):
        idx = pd.date_range("2025-01-01", periods=5, freq="D", tz="UTC")
        close = pd.DataFrame({"A": [100, 110, 121, 121, 121.0], "B": [100.0] * 5}, index=idx)
        liq = pd.DataFrame(1e9, index=idx, columns=["A", "B"])
        w = pd.DataFrame({"A": [0.5] * 5, "B": [-0.5] * 5}, index=idx)
        daily = run_book(w, close, None, liq, rebalance_every=1).daily
        slow = run_book(w, close, None, liq, rebalance_every=3)
        self.assertEqual(slow.daily["turnover"].iloc[1], 0.0)          # no trade on days 1, 2
        self.assertEqual(slow.daily["turnover"].iloc[2], 0.0)
        self.assertAlmostEqual(slow.weights["A"].iloc[1], 0.55)        # drifted, not reset
        self.assertAlmostEqual(slow.weights["A"].iloc[2], 0.605)
        self.assertAlmostEqual(slow.daily["turnover"].iloc[3], 0.105)  # back to 0.5 on day 3
        self.assertAlmostEqual(slow.daily["gross"].iloc[1], 0.55 * 0.10)
        self.assertAlmostEqual(daily["turnover"].iloc[1], 0.05)         # daily book resets each day
        # maker bound: lower fee, no spread
        mk = run_book(w, close, None, liq, fee_bps=1.5, spread_mult=0.0).daily
        self.assertAlmostEqual(mk["cost"].iloc[0], -1.5 / 1e4)

    def test_spread_tiers_and_summary(self):
        liq = pd.DataFrame({"x": [3e6, 6e6, 5e7, 5e8]})
        self.assertEqual(half_spread_bps(liq)["x"].tolist(), [8.0, 5.0, 2.5, 0.5])
        rng = np.random.default_rng(0)
        daily = pd.DataFrame({"gross": rng.normal(0.001, 0.01, 730)})
        daily["funding"] = 0.0
        daily["cost"] = -0.0002
        daily["net"] = daily["gross"] + daily["cost"]
        daily["turnover"] = 0.2
        daily["names"] = 20
        s = summarize(daily)
        self.assertEqual(s["years"], 2.0)
        self.assertAlmostEqual(s["ann_cost_pct"], -7.3, places=1)
        self.assertAlmostEqual(s["sharpe_se"], np.sqrt((1 + 0.5 * s["sharpe"] ** 2) / 2.0), places=2)
        self.assertEqual(summarize(daily.iloc[:10]), {"days": 10})


if __name__ == "__main__":
    unittest.main()
