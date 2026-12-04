"""Regression tests for four defects found while building liq_map:

  1. CtxStore kept ~1 hour of history at the feed's real cadence (not 24 h)
  2. OiChange estimated its "24 h" sigma from the last 6-12 minutes
  3. the boot prefetch returned zero 1m candles
  4. realized_volatility() returned an hourly figure during the first hour

    python -m unittest tests.test_core_fixes -v
"""
from __future__ import annotations

import asyncio
import math
import random
import time
import unittest

from src.data import warmup
from src.data.candles import Candle, MAX_CANDLES
from src.data.context import CtxStore
from src.data.market_state import MarketState
from src.signals.oi_change import OiChange


class CtxStoreTests(unittest.TestCase):
    def test_one_hz_feed_keeps_a_full_day(self):
        cs = CtxStore(["BTC"])
        t0 = 1_800_000_000.0
        for i in range(26 * 3600):                       # 26 h at one event per second
            cs.add("BTC", 50_000.0, 50_000.0, 0.0, 1000.0 + i, ts=t0 + i)
        q = cs._hist["BTC"]
        self.assertLessEqual(len(q), 6000)
        self.assertGreaterEqual(q[-1].ts - q[0].ts, 24 * 3600)
        self.assertEqual(cs.last("BTC").open_interest, 1000.0 + 26 * 3600 - 1)   # newest event
        back = cs.oi_at_minutes_ago("BTC", 60)
        self.assertIsNotNone(back)
        self.assertAlmostEqual(back, cs.last("BTC").open_interest - 3600, delta=20)

    def test_sparse_feed_is_unchanged(self):
        cs = CtxStore(["BTC"])
        for i in range(10):
            cs.add("BTC", 1.0, 1.0, 0.0, float(i), ts=1000.0 + 60 * i)
        self.assertEqual(len(cs._hist["BTC"]), 10)


class OiChangeTests(unittest.TestCase):
    def _run(self, hours: float, calls_per_tick: int):
        async def go():
            random.seed(7)
            ms = MarketState(["BTC"])
            sig = OiChange()
            t0, oi = 1_800_000_000.0, 47_000.0
            out = []
            for k in range(int(hours * 3600 / 30)):
                oi *= math.exp(random.gauss(0, 0.0004))          # ~0.5%/h random walk
                ms.ingest_ctx("BTC", mark_px=50_000, oracle_px=50_000,
                              open_interest=oi, ts=t0 + 30 * k)
                for _ in range(calls_per_tick):                  # the trader calls it 1-2x per tick
                    v = await sig.compute("BTC", ms)
                out.append((30 * k, v))
            return sig, out
        return asyncio.run(go())

    def test_sigma_window_is_a_day_and_the_signal_is_not_saturated(self):
        for calls in (1, 2):
            sig, out = self._run(30, calls)
            self.assertEqual(sig._slots, 288)                    # 24 h of 5-minute samples
            self.assertEqual(len(sig._history["BTC"]), 288)
            late = [v for t, v in out if t > 26 * 3600]
            strong = sum(abs(v.value) >= 0.9 for v in late) / len(late)
            # on a pure random walk |z| >= ~2.2 (value >= 0.9) must be rare;
            # the old code sat there 70-84% of the time
            self.assertLess(strong, 0.10)
            zs = [abs(v.meta["z"]) for v in late if "z" in v.meta]
            self.assertLess(sorted(zs)[len(zs) // 2], 1.2)

    def test_stays_silent_until_two_hours_of_samples(self):
        sig, out = self._run(3.5, 2)
        first_live = next(t for t, v in out if v.meta.get("reason") != "warmup"
                          and v.meta.get("reason") != "no_oi_history")
        # 60 min until the OI lookback exists + 24 samples x 5 min
        self.assertGreaterEqual(first_live, 60 * 60 + 23 * 300)
        self.assertLessEqual(first_live, 60 * 60 + 25 * 300)


class WarmupTests(unittest.TestCase):
    def test_requests_never_start_before_what_the_buffer_holds(self):
        calls: list[tuple[str, int, int]] = []

        async def fake_fetch(client, symbol, interval, start_ms, end_ms):
            calls.append((interval, start_ms, end_ms))
            tf = warmup.TIMEFRAME_SECONDS[interval]
            # behave like the venue: nothing older than its newest 5000 bars
            oldest = int(time.time()) - 5000 * tf
            first = max(start_ms // 1000, oldest)
            first -= first % tf
            return [Candle(ts=t, open=1, high=1, low=1, close=1, volume=1)
                    for t in range(first, end_ms // 1000, tf)]

        orig = warmup._fetch_candles
        warmup._fetch_candles = fake_fetch
        try:
            ms = MarketState(["BTC"], candle_timeframes=["1m", "5m", "15m", "1h", "4h"])
            asyncio.run(warmup.warmup_symbol(ms, "BTC", lookback_days=14))
        finally:
            warmup._fetch_candles = orig
        now_ms = time.time() * 1000
        first_1m = min(s for iv, s, _ in calls if iv == "1m")
        self.assertLessEqual(now_ms - first_1m, (MAX_CANDLES + 2) * 60_000)
        self.assertGreaterEqual(len(ms.candles("BTC", "1m")), MAX_CANDLES - 2)   # was 0
        self.assertGreaterEqual(len(ms.candles("BTC", "5m")), MAX_CANDLES - 2)
        first_1h = min(s for iv, s, _ in calls if iv == "1h")
        self.assertAlmostEqual((now_ms - first_1h) / 86_400_000, 14, delta=0.01)  # long TFs unchanged


class VolatilityUnitTests(unittest.TestCase):
    def test_fallback_is_per_minute_like_the_main_path(self):
        ms = MarketState(["BTC"], candle_timeframes=["1m", "1h"])
        t0 = 1_800_000_000 - 1_800_000_000 % 3600
        px, bars = 50_000.0, []
        for i in range(30):                              # ±1% per hour, no 1m data at all
            nxt = px * (1.01 if i % 2 else 1 / 1.01)
            bars.append(Candle(ts=t0 + 3600 * i, open=px, high=max(px, nxt), low=min(px, nxt),
                               close=nxt, volume=1.0))
            px = nxt
        ms.candles_store.ingest_rest_candles("BTC", "1h", bars)
        v = ms.realized_volatility("BTC", 60)
        self.assertAlmostEqual(v, math.log(1.01) / math.sqrt(60), delta=1e-5)


if __name__ == "__main__":
    unittest.main()
