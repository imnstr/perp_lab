from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field

from .candles      import CandleStore, Candle, TIMEFRAME_SECONDS
from .orderbook    import OrderBookStore
from .cvd          import CvdStore
from .funding      import FundingStore
from .liquidations import LiquidationStore, Liquidation
from .context      import CtxStore


class MarketState:
    """Единый фасад над всеми store'ами. Сигналы и gates читают только его.
    Обновляется ингестом ws-событий через ingest_* методы."""

    def __init__(
        self,
        symbols: list[str],
        candle_timeframes: list[str] | None = None,
        liquidations_retention_s: int = 3600,
        orderbook_ema_period: int = 30,
        orderbook_imb_depth: int = 20,
        funding_window: int = 50,
        vol_median_window_days: int = 30,
    ):
        self.symbols = symbols
        self.candles_store     = CandleStore(symbols, candle_timeframes)
        self.orderbook_store   = OrderBookStore(symbols, orderbook_ema_period, orderbook_imb_depth)
        self.cvd_store         = CvdStore(symbols, candle_timeframes)
        self.funding_store     = FundingStore(symbols, funding_window)
        self.liquidation_store = LiquidationStore(symbols, liquidations_retention_s)
        self.ctx_store         = CtxStore(symbols)   # C2 (Fable): derivatives timeseries
        # Public position ledger (liq_map). None unless cfg.liq_map.enabled —
        # every consumer must tolerate None.
        self.position_ledger = None

        self._regime:    dict[str, str]   = {s: "chop" for s in symbols}
        self._last_trade_ts: dict[str, float] = {s: 0.0 for s in symbols}

        # A3 (Fable): dedup trades by tid. Fable насчитал 2127 duplicate tid rows
        # после WS reconnect, до 1006s stale. Ring buffer последних 10k tid per symbol.
        self._seen_tids: dict[str, deque[int]] = {s: deque(maxlen=10_000) for s in symbols}
        self._seen_tids_set: dict[str, set[int]] = {s: set() for s in symbols}

        # realized vol tracker — deque последних N часовых стандартных отклонений
        self._vol_median_window_days = vol_median_window_days
        self._hourly_vols: dict[str, deque[float]] = {
            s: deque(maxlen=24 * vol_median_window_days) for s in symbols
        }

    # ─── ingest ──────────────────────────────────────────────────────────

    def ingest_trade(self, symbol: str, ts: float, price: float, size: float, side: str,
                     tid: int | None = None) -> bool:
        """side: 'buy' (market buy, aggressor hits ask) | 'sell' (aggressor hits bid).
        tid: optional trade id — если передан, дубликаты (повторы при WS reconnect)
        пропускаются. A3 fix (Fable: 2127 stale dupes в parquet).
        Returns False for a skipped duplicate, True otherwise — downstream
        consumers of the same print (ledger address discovery) reuse the dedup."""
        if tid is not None and tid != 0:
            seen_set = self._seen_tids_set[symbol]
            if tid in seen_set:
                return False  # duplicate — skip
            seen_q = self._seen_tids[symbol]
            # Если deque переполнен — удалить старый tid из set
            if len(seen_q) == seen_q.maxlen:
                seen_set.discard(seen_q[0])
            seen_q.append(tid)
            seen_set.add(tid)
        self.candles_store.add_tick(symbol, ts, price, size)
        self.cvd_store.add_trade(symbol, ts, price, size, side)
        self._last_trade_ts[symbol] = ts
        return True

    def ingest_book_snapshot(self, symbol: str, bids, asks, ts: float | None = None):
        self.orderbook_store.apply_snapshot(symbol, bids, asks, ts)

    def ingest_book_update(self, symbol: str, side: str, price: float, size: float, ts: float | None = None):
        self.orderbook_store.apply_update(symbol, side, price, size, ts)

    def ingest_funding(self, symbol: str, rate: float, ts: int | None = None):
        self.funding_store.add(symbol, rate, ts)

    def ingest_liquidation(self, liq: Liquidation):
        self.liquidation_store.add(liq)

    def ingest_ctx(self, symbol: str, mark_px=None, oracle_px=None,
                   funding: float = 0.0, open_interest: float = 0.0,
                   premium=None, ts: float | None = None):
        """C2 (Fable): ingest activeAssetCtx event (OI/funding/premium/mark/oracle)."""
        self.ctx_store.add(symbol, mark_px, oracle_px, funding, open_interest, premium, ts)
        if self.position_ledger is not None and mark_px:
            # liquidations trigger on mark price: feed every mark so level
            # crossings are stamped when they happen (scan is throttled inside)
            self.position_ledger.on_mark(symbol, mark_px, ts if ts is not None else time.time())

    def open_interest_series(self, symbol: str, n: int | None = None) -> list[float]:
        """Возвращает временной ряд open_interest."""
        return self.ctx_store.series(symbol, "open_interest", n)

    def oi_change_pct(self, symbol: str, minutes: int) -> float | None:
        """log(OI_t / OI_{t-minutes}) × 100 — изменение OI за окно в процентах."""
        last = self.ctx_store.last(symbol)
        if last is None or last.open_interest <= 0:
            return None
        oi_prev = self.ctx_store.oi_at_minutes_ago(symbol, minutes)
        if oi_prev is None or oi_prev <= 0:
            return None
        import math
        return math.log(last.open_interest / oi_prev) * 100

    # ─── regime ──────────────────────────────────────────────────────────

    def last_regime(self, symbol: str) -> str:
        return self._regime.get(symbol, "chop")

    def set_regime(self, symbol: str, regime: str):
        self._regime[symbol] = regime

    # ─── candle / price queries ──────────────────────────────────────────

    def candles(self, symbol: str, timeframe: str, n: int | None = None) -> list[Candle]:
        return self.candles_store.candles(symbol, timeframe, n)

    def last_price(self, symbol: str) -> float | None:
        return self.candles_store.last_price(symbol)

    # ─── cvd ─────────────────────────────────────────────────────────────

    def cvd_series(self, symbol: str, timeframe: str, n: int | None = None) -> list[float]:
        return self.cvd_store.series(symbol, timeframe, n)

    # ─── funding ─────────────────────────────────────────────────────────

    def funding_series(self, symbol: str, n: int | None = None) -> list[float]:
        return self.funding_store.series(symbol, n)

    def funding_spike_paused(self, symbol: str) -> bool:
        return self.funding_store.is_paused(symbol)

    # ─── liquidations ────────────────────────────────────────────────────

    def liquidations_in_window(self, symbol: str, from_ts: float, to_ts: float) -> list[Liquidation]:
        return self.liquidation_store.in_window(symbol, from_ts, to_ts)

    def last_liq_cascade_ts(self, symbol: str) -> float | None:
        return self.liquidation_store.last_cascade_ts(symbol)

    def detect_liq_cascade(self, symbol: str, now: float | None = None):
        return self.liquidation_store.detect_cascade(symbol, now)

    # ─── orderbook ───────────────────────────────────────────────────────

    def book_imbalance_ema(self, symbol: str) -> float | None:
        return self.orderbook_store.imbalance_ema(symbol)

    def mid(self, symbol: str) -> float | None:
        return self.orderbook_store.mid(symbol)

    def depth(self, symbol: str, n: int = 20) -> tuple[float, float]:
        return self.orderbook_store.depth(symbol, n)

    # ─── volatility ──────────────────────────────────────────────────────

    def atr(self, symbol: str, period: int = 14, timeframe: str = "1h") -> float:
        """Wilder Average True Range. Единица — та же что у цены (USD/base).
        Возвращает 0 если данных недостаточно."""
        candles = self.candles_store.candles(symbol, timeframe)
        if len(candles) < period + 1:
            return 0.0
        trs: list[float] = []
        for i in range(1, len(candles)):
            h, l = candles[i].high, candles[i].low
            pc  = candles[i - 1].close
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        # Wilder smoothing: первый ATR = среднее за период, дальше ATR_i = (ATR_{i-1}*(P-1) + TR_i)/P
        atr = sum(trs[:period]) / period
        for tr in trs[period:]:
            atr = (atr * (period - 1) + tr) / period
        return atr

    def realized_volatility(self, symbol: str, lookback_minutes: int = 60) -> float:
        """Realized vol на 1m-return'ах через bipower variation (устойчива к jump'ам).
        BPV_t = (π/2) × Σ |r_{i-1}| × |r_i|, медленная чем RV, но без jump-inflation.
        Fable fix: раньше stdev 24 часовых returns (~15% RSE), слишком медленно для ML
        таргета. Теперь 60min 1m-returns, точность ~5% RSE."""
        candles = self.candles_store.candles(symbol, "1m")
        n_needed = lookback_minutes + 2
        if len(candles) < n_needed:
            # fallback — 1h если 1m недостаточно
            h1 = self.candles_store.candles(symbol, "1h")
            if len(h1) < 3:
                return 0.0
            prices = [c.close for c in h1[-25:]]
            returns = [math.log(prices[i]/prices[i-1]) for i in range(1, len(prices)) if prices[i-1] > 0]
            if not returns: return 0.0
            # per-HOUR vol → per-1m-bar vol, the unit of the main path below.
            # Without the /sqrt(60) the first hour after boot read ~8x too high.
            return math.sqrt(sum(r*r for r in returns) / len(returns)) / math.sqrt(60.0)

        prices = [c.close for c in candles[-n_needed:]]
        returns = [math.log(prices[i]/prices[i-1]) for i in range(1, len(prices)) if prices[i-1] > 0]
        if len(returns) < 10:
            return 0.0
        # Bipower variation
        bpv_sum = 0.0
        for i in range(1, len(returns)):
            bpv_sum += abs(returns[i-1]) * abs(returns[i])
        bpv = (math.pi / 2) * bpv_sum
        # Нормализуем на единицу времени (per bar vol)
        return math.sqrt(bpv / len(returns))

    def realized_volatility_rv(self, symbol: str, lookback_minutes: int = 60) -> float:
        """Классическая RV = Σ r² / n. Jump-sensitive."""
        candles = self.candles_store.candles(symbol, "1m")
        if len(candles) < lookback_minutes + 2:
            return 0.0
        prices = [c.close for c in candles[-(lookback_minutes + 2):]]
        returns = [math.log(prices[i]/prices[i-1]) for i in range(1, len(prices)) if prices[i-1] > 0]
        if len(returns) < 10:
            return 0.0
        return math.sqrt(sum(r*r for r in returns) / len(returns))

    def jump_share(self, symbol: str, lookback_minutes: int = 60) -> float:
        """Доля вариации приходящаяся на jumps: max(RV - BPV, 0) / RV ∈ [0, 1]."""
        rv  = self.realized_volatility_rv(symbol, lookback_minutes)
        bpv = self.realized_volatility(symbol, lookback_minutes)
        if rv == 0:
            return 0.0
        jump = max(rv * rv - bpv * bpv, 0.0)
        return jump / (rv * rv)

    def record_hourly_volatility(self, symbol: str):
        """Вызывается периодически (scheduler, раз в час) чтобы наполнять
        историю для median_volatility."""
        v = self.realized_volatility(symbol, lookback_minutes=60)
        if v > 0:
            self._hourly_vols[symbol].append(v)

    def median_volatility(self, symbol: str) -> float:
        series = sorted(self._hourly_vols[symbol])
        if not series:
            return 0.0
        n = len(series)
        if n % 2 == 1:
            return series[n // 2]
        return (series[n // 2 - 1] + series[n // 2]) / 2

    # ─── correlations ────────────────────────────────────────────────────

    def rolling_correlation(self, a: str, b: str, window_hours: int = 1) -> float | None:
        ca = self.candles_store.candles(a, "1h", n=window_hours + 1)
        cb = self.candles_store.candles(b, "1h", n=window_hours + 1)
        if len(ca) < 3 or len(cb) < 3:
            return None
        n = min(len(ca), len(cb))
        ra = [math.log(ca[i].close / ca[i - 1].close)
              for i in range(1, n) if ca[i - 1].close > 0]
        rb = [math.log(cb[i].close / cb[i - 1].close)
              for i in range(1, n) if cb[i - 1].close > 0]
        if len(ra) < 2 or len(rb) < 2:
            return None
        m = min(len(ra), len(rb))
        ra, rb = ra[-m:], rb[-m:]
        mean_a = sum(ra) / m
        mean_b = sum(rb) / m
        cov    = sum((ra[i] - mean_a) * (rb[i] - mean_b) for i in range(m)) / m
        var_a  = sum((r - mean_a) ** 2 for r in ra) / m
        var_b  = sum((r - mean_b) ** 2 for r in rb) / m
        if var_a <= 0 or var_b <= 0:
            return None
        return cov / math.sqrt(var_a * var_b)

    def correlation_lookup(self, a: str, b: str) -> float | None:
        return self.rolling_correlation(a, b, window_hours=24)

    def price_change_pct(self, symbol: str, minutes: int) -> float | None:
        tf = "1m" if minutes <= 60 else "15m"
        bars_needed = minutes // (1 if tf == "1m" else 15) + 1
        candles = self.candles_store.candles(symbol, tf, n=bars_needed)
        if len(candles) < 2:
            return None
        first = candles[0].close
        last  = candles[-1].close
        if first <= 0:
            return None
        return (last - first) / first * 100
