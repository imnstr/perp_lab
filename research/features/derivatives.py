"""Derivatives features: OI change, funding change, premium z-score.

Fable-рекомендации:
- OI change 60m → 60m forward return: IC = -0.219, t = -4.5, single surviving signal
- Funding change 60m: IC +0.090 (but fades without BTC/ETH)
- Premium z (4h): per-symbol IC inconsistent, но держим как feature
- OI × momentum interaction: d_oi_60 × sign(mom_60)
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _log_change(s: pd.Series, w: int) -> pd.Series:
    """log(s_t / s_{t-w}) × 100%."""
    prev = s.shift(w)
    return (np.log(s / prev) * 100).where((s > 0) & (prev > 0), np.nan)


def _z(s: pd.Series, w: int) -> pd.Series:
    mu = s.rolling(w, min_periods=max(10, w // 4)).mean()
    sd = s.rolling(w, min_periods=max(10, w // 4)).std().replace(0, np.nan)
    return (s - mu) / sd


def compute_derivatives(panel: pd.DataFrame) -> pd.DataFrame:
    """Expects panel columns: open_interest, funding, premium, close (для mom interaction)."""
    out = pd.DataFrame(index=panel.index)

    if "open_interest" in panel.columns:
        out["oi_chg_15"]  = _log_change(panel["open_interest"], 15)
        out["oi_chg_60"]  = _log_change(panel["open_interest"], 60)
        # interaction: ΔOI × sign(mom_60). Signed positioning direction.
        mom_60 = panel["close"].pct_change(60) if "close" in panel.columns else pd.Series(index=panel.index, data=0.0)
        out["oi_x_mom_60"] = out["oi_chg_60"] * np.sign(mom_60)

    if "funding" in panel.columns:
        out["funding_chg_15"] = panel["funding"].diff(15)
        out["funding_chg_60"] = panel["funding"].diff(60)
        out["funding_z_4h"]   = _z(panel["funding"], 240)

    if "premium" in panel.columns:
        out["premium_z_4h"]  = _z(panel["premium"], 240)
        out["premium"]       = panel["premium"]

    return out
