from __future__ import annotations

import numpy as np
from .base import BaseSignal, SignalValue


class RegimeFilter(BaseSignal):
    """Выход — не -1..+1, а enum {trend, range, chop} в meta.
    value — numeric для сортировки: +1 trend, 0 chop, -1 range."""

    name = "regime"

    def __init__(self, adx_trend_min: float, adx_range_max: float,
                 hurst_trend_min: float, hurst_range_max: float,
                 adx_period: int, hurst_window: int):
        self.adx_trend_min  = adx_trend_min
        self.adx_range_max  = adx_range_max
        self.hurst_trend_min = hurst_trend_min
        self.hurst_range_max = hurst_range_max
        self.adx_period     = adx_period
        self.hurst_window   = hurst_window

    async def compute(self, symbol: str, market_state) -> SignalValue:
        candles_4h = market_state.candles(symbol, "4h")
        candles_1h = market_state.candles(symbol, "1h")
        if not candles_4h or len(candles_4h) < self.adx_period + 1:
            return SignalValue(self.name, 0.0, {"regime": "unknown"})

        adx = _adx([c.high for c in candles_4h],
                   [c.low  for c in candles_4h],
                   [c.close for c in candles_4h],
                   self.adx_period)
        closes = [c.close for c in candles_1h[-self.hurst_window:]]
        h = _hurst(closes) if len(closes) >= 100 else 0.5

        if adx >= self.adx_trend_min and h >= self.hurst_trend_min:
            regime = "trend"
        elif adx <= self.adx_range_max and h <= self.hurst_range_max:
            regime = "range"
        else:
            regime = "chop"
        numeric = {"trend": 1.0, "chop": 0.0, "range": -1.0}[regime]
        return SignalValue(self.name, numeric, {"regime": regime, "adx": adx, "hurst": h})


def _adx(high, low, close, period):
    high  = np.asarray(high, dtype=float)
    low   = np.asarray(low,  dtype=float)
    close = np.asarray(close, dtype=float)
    plus_dm  = np.where((high[1:] - high[:-1]) > (low[:-1] - low[1:]),
                        np.maximum(high[1:] - high[:-1], 0), 0.0)
    minus_dm = np.where((low[:-1] - low[1:]) > (high[1:] - high[:-1]),
                        np.maximum(low[:-1] - low[1:], 0), 0.0)
    tr = np.maximum.reduce([
        high[1:] - low[1:],
        np.abs(high[1:] - close[:-1]),
        np.abs(low[1:]  - close[:-1]),
    ])
    atr = _wilder(tr, period)
    plus_di  = 100 * _wilder(plus_dm,  period) / np.maximum(atr, 1e-9)
    minus_di = 100 * _wilder(minus_dm, period) / np.maximum(atr, 1e-9)
    dx = 100 * np.abs(plus_di - minus_di) / np.maximum(plus_di + minus_di, 1e-9)
    return float(_wilder(dx, period)[-1])


def _wilder(x, period):
    x = np.asarray(x, dtype=float)
    out = np.zeros_like(x)
    out[:period] = x[:period].mean()
    for i in range(period, len(x)):
        out[i] = (out[i - 1] * (period - 1) + x[i]) / period
    return out


def _hurst(ts):
    ts = np.asarray(ts, dtype=float)
    lags = range(2, 20)
    tau = [np.std(np.subtract(ts[lag:], ts[:-lag])) for lag in lags]
    tau = np.array(tau)
    tau[tau == 0] = 1e-9
    poly = np.polyfit(np.log(list(lags)), np.log(tau), 1)
    return float(poly[0])
