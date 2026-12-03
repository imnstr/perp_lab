"""Price/vol/cross-sectional features.

- mom_w: vol-normalized log returns (5m, 15m, 60m, 240m, 1440m)
- vwap_dev_60: distance mid from VWAP, normalized
- bipower_vol_15: jump-robust realized vol
- eff_60: efficiency ratio (trend quality)
- jump_share_60: variance explained by jumps
- β-residual against BTC (cross-asset) — считается отдельно через compute_cross_asset()
- xs_rank_60: cross-sectional rank — отдельно
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _bipower(returns: pd.Series, w: int) -> pd.Series:
    """BPV = (π/2) × Σ |r_{i-1}| × |r_i| / w, корень = vol per bar."""
    ar = returns.abs()
    bpv_sum = (ar.shift(1) * ar).rolling(w, min_periods=w // 2).sum()
    return np.sqrt((np.pi / 2) * bpv_sum / w)


def compute_price_features(panel: pd.DataFrame) -> pd.DataFrame:
    """Single-symbol price/vol features. Expects: close."""
    out = pd.DataFrame(index=panel.index)
    if "close" not in panel.columns:
        return out
    ret1 = np.log(panel["close"] / panel["close"].shift(1))

    # realized vol
    out["rv_15"] = ret1.rolling(15, min_periods=10).std()
    out["bipower_15"] = _bipower(ret1, 15)
    out["bipower_60"] = _bipower(ret1, 60)

    # jump share
    rv2 = (ret1 ** 2).rolling(60, min_periods=20).sum()
    bpv2 = out["bipower_60"] ** 2
    out["jump_share_60"] = ((rv2 - bpv2).clip(lower=0) / rv2.replace(0, np.nan)).fillna(0)

    # Vol-normalized momentum across horizons
    for w in (5, 15, 60, 240, 1440):
        sigma = ret1.rolling(max(w, 60), min_periods=30).std().replace(0, np.nan)
        out[f"mom_{w}"] = (np.log(panel["close"] / panel["close"].shift(w)) / (sigma * np.sqrt(w))).fillna(0)

    # Efficiency ratio: net / sum(abs) на 60 барах
    net_move = (panel["close"] - panel["close"].shift(60)).abs()
    gross_move = ret1.abs().rolling(60, min_periods=20).sum() * panel["close"]
    out["eff_60"] = (net_move / gross_move.replace(0, np.nan)).fillna(0)

    # VWAP deviation (если vwap доступен)
    if "vwap" in panel.columns:
        vwap_60 = panel["vwap"].rolling(60, min_periods=20).mean()
        sigma_60 = ret1.rolling(60, min_periods=20).std() * np.sqrt(60)
        out["vwap_dev_60"] = (np.log(panel["close"] / vwap_60) / sigma_60.replace(0, np.nan)).fillna(0)

    return out


def compute_cross_asset(panels: dict[str, pd.DataFrame], leader: str = "BTC",
                        beta_window: int = 288, hl_bars: int = 96) -> dict[str, pd.DataFrame]:
    """Для каждого follower-символа считает β-residuals against leader.

    panels: {symbol: 1-min panel с 'close'}
    beta_window: окно для β (bars) — ~24h на 5m, ~288 на 1m значит 4.8ч
    hl_bars: half-life for EW weighting

    Returns: {symbol: df with [beta, resid_60, resid_240, xs_rank_60]}
    """
    import math
    if leader not in panels:
        return {}
    lead_close = panels[leader]["close"]
    lead_ret = np.log(lead_close / lead_close.shift(1)).fillna(0)
    # EW weights
    lam = 0.5 ** (1.0 / hl_bars) if hl_bars > 0 else 0.5

    def ew_cov_var(x: pd.Series, y: pd.Series, window: int):
        """Rolling EW cov(x,y), var(y). Returns (cov_series, var_series)."""
        # Простая реализация: pandas.ewm (alpha=1-lam) + rolling cov
        alpha = 1 - lam
        m_x = x.ewm(alpha=alpha, adjust=False, min_periods=window // 4).mean()
        m_y = y.ewm(alpha=alpha, adjust=False, min_periods=window // 4).mean()
        cov = ((x - m_x) * (y - m_y)).ewm(alpha=alpha, adjust=False, min_periods=window // 4).mean()
        var = ((y - m_y) ** 2).ewm(alpha=alpha, adjust=False, min_periods=window // 4).mean()
        return cov, var

    out = {}
    for sym, panel in panels.items():
        if sym == leader:
            continue
        aligned = panel.set_index("ts" if "ts" in panel.columns else panel.index)
        # align with leader by ts
        if "ts" in panels[leader].columns:
            lead_idx = panels[leader].set_index("ts")["close"]
        else:
            lead_idx = lead_close
        self_close = aligned["close"] if "close" in aligned.columns else panel["close"]
        # Reindex to common ts if possible
        common = self_close.index.intersection(lead_idx.index) if hasattr(lead_idx, "index") else None
        if common is not None and len(common) > 50:
            s_c = self_close.loc[common]
            l_c = lead_idx.loc[common]
        else:
            s_c = self_close
            l_c = lead_close
        r_self = np.log(s_c / s_c.shift(1)).fillna(0)
        r_lead = np.log(l_c / l_c.shift(1)).fillna(0)

        cov, var = ew_cov_var(r_self, r_lead, beta_window)
        beta = (cov / var.replace(0, np.nan)).clip(-5, 5)
        # Shrink 0.7 β̂ + 0.3 × 1.0
        beta_shrunk = 0.7 * beta + 0.3 * 1.0
        resid = r_self - beta_shrunk * r_lead

        df = pd.DataFrame(index=panel.index)
        df["beta"] = beta_shrunk.reindex(panel.index, method="nearest").fillna(1.0) if hasattr(beta_shrunk, "reindex") else beta_shrunk.values
        df["resid_60"]  = resid.rolling(60, min_periods=20).sum().reindex(panel.index, method="nearest").fillna(0) if hasattr(resid, "reindex") else 0
        df["resid_240"] = resid.rolling(240, min_periods=60).sum().reindex(panel.index, method="nearest").fillna(0) if hasattr(resid, "reindex") else 0
        out[sym] = df

    return out


def compute_cross_sectional_rank(panels: dict[str, pd.DataFrame], window: int = 60):
    """Для каждой минуты ранжирует 60-min return'ы по всем символам, [-0.5, +0.5]."""
    returns_60 = {}
    for sym, panel in panels.items():
        if "close" in panel.columns:
            returns_60[sym] = pd.Series(
                np.log(panel["close"] / panel["close"].shift(window)),
                index=panel.index,
            ).fillna(0)
    if not returns_60:
        return {}
    df = pd.DataFrame(returns_60)
    ranked = df.rank(axis=1, pct=True) - 0.5
    return {sym: pd.DataFrame({"xs_rank_60": ranked[sym]}) for sym in ranked.columns}
