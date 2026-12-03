"""Собирает все features в единую матрицу X + target y.

Выход: X — DataFrame с колонками-признаками, индекс (symbol, ts).
       y — Series того же индекса с vol-normalized forward log-return.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .microstructure import compute_microstructure
from .derivatives import compute_derivatives
from .price import compute_price_features, compute_cross_asset, compute_cross_sectional_rank


def build_features(panels: dict[str, pd.DataFrame], leader: str = "BTC") -> pd.DataFrame:
    """Returns long-format feature matrix, index MultiIndex(symbol, ts)."""
    cross_assets = compute_cross_asset(panels, leader=leader)
    xs_ranks = compute_cross_sectional_rank(panels)

    rows = []
    for sym, panel in panels.items():
        p = panel.reset_index(drop=True)
        micro = compute_microstructure(p)
        deriv = compute_derivatives(p)
        price = compute_price_features(p)

        feat = pd.concat([micro, deriv, price], axis=1)
        if sym in cross_assets:
            feat = pd.concat([feat, cross_assets[sym].reset_index(drop=True)], axis=1)
        if sym in xs_ranks:
            feat = pd.concat([feat, xs_ranks[sym].reset_index(drop=True)], axis=1)

        feat["symbol"] = sym
        feat["ts"]     = p["ts"].values if "ts" in p.columns else p.index.values
        rows.append(feat)

    big = pd.concat(rows, ignore_index=True)
    big = big.set_index(["symbol", "ts"])
    return big


def build_target(panels: dict[str, pd.DataFrame], horizon_min: int = 60,
                 vol_window: int = 60, clip: float = 4.0) -> pd.Series:
    """Target: y = log(close[t+h] / close[t+1]) / (sigma * sqrt(h)), clipped ±clip.
    Начинаем от t+1 чтобы не было data leakage (feature at t decides at t+1)."""
    parts = []
    for sym, panel in panels.items():
        p = panel.reset_index(drop=True)
        ts = p["ts"].values if "ts" in p.columns else p.index.values
        close = p["close"]
        ret1 = np.log(close / close.shift(1)).fillna(0)
        sigma = ret1.rolling(vol_window, min_periods=20).std().replace(0, np.nan)
        fwd_ret = np.log(close.shift(-horizon_min - 1) / close.shift(-1))
        y_raw = fwd_ret / (sigma * np.sqrt(horizon_min))
        y = y_raw.clip(-clip, clip)
        df = pd.DataFrame({"symbol": sym, "ts": ts, "y": y.values})
        parts.append(df)
    big = pd.concat(parts, ignore_index=True)
    big = big.set_index(["symbol", "ts"])
    return big["y"]
