"""Microstructure features из Fable-рекомендаций.

Все формулы на панельных 1-min данных. Pure causal (только прошлое), rolling.

Features:
    tfi_5, tfi_15, tfi_60     — trade flow imbalance (buy-sell)/vol
    cvd_imb_15, cvd_imb_60    — same as tfi на более длинном окне (топовый по IC)
    flow_z_60                 — z-score signed notional
    trade_intensity_z_60      — arrival rate z-score
    aggressor_runlen          — consecutive same-side bars
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _tfi(df: pd.DataFrame, w: int) -> pd.Series:
    """Trade flow imbalance: rolling (buy - sell) / (buy + sell)."""
    buy  = df["buy_vol"].rolling(w, min_periods=w).sum()
    sell = df["sell_vol"].rolling(w, min_periods=w).sum()
    total = buy + sell
    return ((buy - sell) / total).where(total > 0, 0.0)


def _flow_z(df: pd.DataFrame, w: int, baseline_w: int = 1440) -> pd.Series:
    """Z-score of rolling signed volume vs baseline SD."""
    sv = df["cvd_delta"]
    rolling_sum = sv.rolling(w, min_periods=w).sum()
    baseline_sd = sv.rolling(baseline_w, min_periods=60).std()
    return rolling_sum / (np.sqrt(w) * baseline_sd).replace(0, np.nan)


def _run_length(side_sign: pd.Series) -> pd.Series:
    """Длина последовательности одинакового знака. Positive run → positive result."""
    # sign: +1 / -1 / 0
    # считаем длину текущей серии по знаку
    groups = (side_sign != side_sign.shift()).cumsum()
    runlen = side_sign.groupby(groups).cumcount() + 1
    return runlen * side_sign.apply(lambda x: 1 if x > 0 else (-1 if x < 0 else 0))


def compute_microstructure(panel: pd.DataFrame) -> pd.DataFrame:
    """Возвращает DataFrame тех же индексов что и panel с microstructure features.
    Входы panel должны содержать: buy_vol, sell_vol, cvd_delta, n_trades, imb_5, imb_20."""
    df = panel.copy()
    out = pd.DataFrame(index=df.index)

    out["tfi_5"]      = _tfi(df, 5)
    out["tfi_15"]     = _tfi(df, 15)
    out["tfi_60"]     = _tfi(df, 60)
    out["cvd_imb_15"] = out["tfi_15"]   # alias для консистентности с planом
    out["cvd_imb_60"] = out["tfi_60"]

    out["flow_z_60"]  = _flow_z(df, 60, baseline_w=1440)

    # Intensity z-score
    tc_ma = df["n_trades"].rolling(60, min_periods=20).mean()
    tc_sd = df["n_trades"].rolling(60, min_periods=20).std().replace(0, np.nan)
    out["trade_intensity_z_60"] = (df["n_trades"] - tc_ma) / tc_sd

    # Aggressor run-length на знаке cvd_delta
    sign = np.sign(df["cvd_delta"]).astype(int)
    out["aggressor_runlen"] = _run_length(pd.Series(sign, index=df.index))

    # L1/depth imbalance smoothed
    if "imb_5" in df.columns:
        out["imb_5_tw_5"] = df["imb_5"].rolling(5, min_periods=1).mean()
    if "imb_20" in df.columns:
        out["imb_20_tw_15"] = df["imb_20"].rolling(15, min_periods=1).mean()

    return out
