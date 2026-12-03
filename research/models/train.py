"""ML training pipeline.

По Fable-рекомендациям:
- target: continuous vol-normalized forward log-return, Huber loss
- CPCV для сейчас (<6 weeks), walk-forward потом
- Stage 0: IC per feature (block t-stats)
- Stage 1: ridge with symbol fixed effects
- Stage 2: LightGBM Huber (опционально, если установлен)
- Metrics: daily rank IC, decile spread bps vs 7.3 bps cost

Usage:
    python -m research.models.train --dump dumps/20261203_213513/parquet/ticks \\
        --horizon 60 --out research/models/weights/

Критерий успеха (Fable):
- Daily rank IC t-stat > 3 после Bonferroni (а не AUC > 0.55 — это шум)
- Decile spread > 10 bps (чтобы покрыть 7.3 bps round-trip cost)
"""
from __future__ import annotations

import argparse
import json
import pickle
import statistics
from pathlib import Path

import numpy as np
import pandas as pd

from research.features.loader  import load_panel
from research.features.compose import build_features, build_target


DEFAULT_SYMBOLS = ["BTC", "ETH", "SOL", "HYPE", "DOGE", "AVAX", "LINK", "SUI"]


def feature_ic(X: pd.DataFrame, y: pd.Series) -> dict[str, float]:
    """Spearman rank IC per feature. Простая реализация."""
    ic = {}
    for col in X.columns:
        x = X[col]
        mask = x.notna() & y.notna()
        if mask.sum() < 50: continue
        xv = x[mask].rank(method="average")
        yv = y[mask].rank(method="average")
        corr = float(xv.corr(yv))
        if not np.isnan(corr):
            ic[col] = corr
    return ic


def daily_rank_ic(y_pred: pd.Series, y_true: pd.Series) -> list[float]:
    """Block t-stat по UTC-дням."""
    # MultiIndex (symbol, ts). ts — unix seconds.
    if y_true.empty: return []
    ts = y_true.index.get_level_values("ts")
    day = (ts // 86400).astype(int)
    ics = []
    for d in sorted(set(day)):
        mask = (day == d)
        if mask.sum() < 20: continue
        pr = y_pred[mask].rank(method="average")
        tr = y_true[mask].rank(method="average")
        c = float(pr.corr(tr))
        if not np.isnan(c): ics.append(c)
    return ics


def purged_walk_forward_splits(index: pd.MultiIndex,
                                train_days: int = 5,
                                test_days: int = 1,
                                purge_minutes: int = 60):
    """Generator of (train_mask, test_mask) pairs. index MultiIndex(symbol, ts)."""
    ts = index.get_level_values("ts")
    days = ts // 86400
    unique_days = sorted(set(days))
    for i in range(train_days, len(unique_days) - test_days + 1):
        train_days_set = set(unique_days[i - train_days:i])
        test_days_set  = set(unique_days[i:i + test_days])
        train_mask = pd.Series(np.isin(days, list(train_days_set)), index=index)
        test_mask  = pd.Series(np.isin(days, list(test_days_set)),  index=index)
        # purge: убрать из train ts которые ближе чем purge_minutes к первому test ts
        if test_mask.any():
            test_min_ts = ts[test_mask.values].min()
            purge_cutoff = test_min_ts - purge_minutes * 60
            train_mask = train_mask & (pd.Series(ts, index=index) < purge_cutoff)
        yield train_mask, test_mask


def ridge_fit_predict(Xtr: pd.DataFrame, ytr: pd.Series,
                     Xte: pd.DataFrame, alpha: float = 10.0) -> pd.Series:
    """Ridge regression. sklearn if available, иначе numpy."""
    try:
        from sklearn.linear_model import Ridge
        model = Ridge(alpha=alpha, fit_intercept=True)
        model.fit(Xtr.values, ytr.values)
        return pd.Series(model.predict(Xte.values), index=Xte.index)
    except ImportError:
        # numpy fallback: (X^T X + αI)^-1 X^T y
        X = Xtr.values
        y = ytr.values
        Xa = np.hstack([X, np.ones((len(X), 1))])  # intercept
        XtX = Xa.T @ Xa
        n_feat = XtX.shape[0]
        reg = alpha * np.eye(n_feat); reg[-1, -1] = 0  # не регуляризуем intercept
        beta = np.linalg.solve(XtX + reg, Xa.T @ y)
        Xte_a = np.hstack([Xte.values, np.ones((len(Xte), 1))])
        return pd.Series(Xte_a @ beta, index=Xte.index)


def lightgbm_fit_predict(Xtr, ytr, Xte, params=None):
    try:
        import lightgbm as lgb
    except ImportError:
        print("[LGBM] skip — lightgbm not installed")
        return None
    params = params or dict(
        objective="huber", learning_rate=0.03, max_depth=3, num_leaves=8,
        min_data_in_leaf=200, feature_fraction=0.5, lambda_l2=10.0,
        extra_trees=True, verbose=-1,
    )
    train_set = lgb.Dataset(Xtr, ytr)
    model = lgb.train(params, train_set, num_boost_round=200)
    return pd.Series(model.predict(Xte), index=Xte.index)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--dump", required=True, help="папка с parquet (trades/book/ctx/bbo)")
    p.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    p.add_argument("--horizon", type=int, default=60, help="forward horizon in minutes")
    p.add_argument("--out", default="research/models/weights")
    args = p.parse_args()

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    out_dir = Path(args.out); out_dir.mkdir(parents=True, exist_ok=True)

    print(f"[LOAD] panels from {args.dump}")
    panels = load_panel(args.dump, symbols)
    print(f"[LOAD] loaded symbols: {list(panels.keys())}")
    for s, p_df in panels.items():
        print(f"  {s}: {len(p_df)} rows")

    print(f"[BUILD] features...")
    X = build_features(panels, leader="BTC")
    print(f"[BUILD] target horizon={args.horizon}min...")
    y = build_target(panels, horizon_min=args.horizon)

    # Выравниваем X и y, dropna
    df = X.join(y.rename("y"), how="inner").dropna(subset=["y"])
    # Заполняем NaN в features нулями (пустое окно rolling)
    feature_cols = [c for c in df.columns if c != "y"]
    df[feature_cols] = df[feature_cols].fillna(0)
    print(f"[BUILD] matrix {df.shape[0]} rows × {len(feature_cols)} features")
    if len(df) < 500:
        print("[WARN] too few rows for meaningful training (<500)")

    # Stage 0 — IC per feature
    ic = feature_ic(df[feature_cols], df["y"])
    ic_sorted = sorted(ic.items(), key=lambda kv: abs(kv[1]), reverse=True)
    print(f"\n[IC] top 10 features by |rank corr|:")
    for name, v in ic_sorted[:10]:
        print(f"  {name:28s} {v:+.4f}")

    # Stage 1 — walk-forward ridge
    print(f"\n[CV] purged walk-forward (5d train, 1d test, 60min purge)")
    all_preds = []
    for i, (tr_mask, te_mask) in enumerate(purged_walk_forward_splits(df.index, 5, 1, 60)):
        n_tr, n_te = int(tr_mask.sum()), int(te_mask.sum())
        if n_tr < 100 or n_te < 20: continue
        Xtr, ytr = df.loc[tr_mask, feature_cols], df.loc[tr_mask, "y"]
        Xte, yte = df.loc[te_mask, feature_cols], df.loc[te_mask, "y"]
        pred = ridge_fit_predict(Xtr, ytr, Xte, alpha=10.0)
        # Store
        all_preds.append(pd.DataFrame({"pred": pred, "y": yte}))
        day_ic = daily_rank_ic(pred, yte)
        print(f"  fold {i}: train={n_tr} test={n_te} daily_IC mean={np.mean(day_ic):+.4f} n_days={len(day_ic)}")

    if not all_preds:
        print("[CV] no folds fit (likely insufficient data; try longer collection)")
        return
    all_preds = pd.concat(all_preds)
    overall_ic = daily_rank_ic(all_preds["pred"], all_preds["y"])
    mean_ic = np.mean(overall_ic) if overall_ic else float("nan")
    t_stat = (mean_ic / (np.std(overall_ic, ddof=1) or 1) * np.sqrt(len(overall_ic))) if overall_ic else 0
    print(f"\n[CV RESULT] OOS daily rank IC: mean={mean_ic:+.4f}  t-stat={t_stat:+.2f}  n_days={len(overall_ic)}")
    print(f"[CV RESULT] (Fable success criterion: t-stat > 3 after Bonferroni ≈ {3.1:.2f})")

    # Decile spread (top10% − bottom10% of predictions)
    if len(all_preds) > 100:
        q = all_preds["pred"].quantile([0.1, 0.9])
        top = all_preds[all_preds["pred"] >= q[0.9]]["y"].mean()
        bot = all_preds[all_preds["pred"] <= q[0.1]]["y"].mean()
        # in "y units" — умножаем на σ×√h чтобы вернуть в % → упрощённо показываем в σ-единицах
        print(f"[DECILE] top-10% y_mean={top:+.3f}σ  bot-10% y_mean={bot:+.3f}σ  spread={top-bot:+.3f}σ")
        print(f"[DECILE] (sigma-units; multiply by typical σ×√h to get bps — needs ≥10 bps to beat costs)")

    # Save
    metrics = {
        "n_rows": int(len(df)), "n_features": len(feature_cols),
        "horizon_min": args.horizon,
        "overall_daily_ic_mean": mean_ic if np.isfinite(mean_ic) else None,
        "overall_daily_ic_tstat": t_stat if np.isfinite(t_stat) else None,
        "top_features_by_ic": dict(ic_sorted[:20]),
    }
    (out_dir / "metrics.json").write_text(json.dumps(metrics, indent=2, default=float))
    print(f"\n[SAVE] metrics → {out_dir / 'metrics.json'}")


if __name__ == "__main__":
    main()
