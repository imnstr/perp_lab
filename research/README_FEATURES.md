# Feature Reference

Catalog of all features computed by `research/features/`. Every feature is
**causal** (uses only data ≤ t) and documented with formula, rationale, and
expected IC range from Fable's 22h audit baseline.

## Sources

Features consume four parquet types collected by `research/data/collector.py`:
- `trades_*` — tid, price, size, side (buy/sell aggressor)
- `book_*`   — mid, spread_bps, best_bid/ask_size, L5/L20 aggregates
- `bbo_*`    — L1 best_bid/ask price+size on every change
- `ctx_*`    — mark_px, oracle_px, funding, open_interest, premium

Loader (`features/loader.py`) builds 1-min panel per symbol with dedup by `tid`.

## Microstructure (`features/microstructure.py`) — 8 features

| Name                  | Formula                                           | Rationale                      | Priority |
|-----------------------|---------------------------------------------------|--------------------------------|----------|
| `tfi_5/15/60`         | rolling(w).sum(buy−sell) / rolling(w).sum(vol)    | Trade flow imbalance, aggressor pressure | high |
| `cvd_imb_15/60`       | alias of tfi (consistency with signals)           | Fable: positive IC all 8 symbols at 15/60m | **high** |
| `flow_z_60`           | 60m signed-vol sum / (√60 × 24h_sd)               | Rare flow bursts stand out    | medium |
| `trade_intensity_z_60`| (n_trades − 60m_mean) / 60m_sd                    | Arrival rate z-score (precedes vol) | medium |
| `aggressor_runlen`    | run-length of same-sign cvd_delta × sign          | Exhaustion / continuation marker | low |
| `imb_5_tw_5`          | rolling(5).mean(imb_5)                            | Smoothed best-levels imbalance | low |
| `imb_20_tw_15`        | rolling(15).mean(imb_20)                          | Deep-book imbalance (noisy)   | low |

**Fable IC @ 15m forward:** `imb_5` cross-sectional +3.1t, `cvd_imb_15` +1.1t, others weaker.

## Derivatives (`features/derivatives.py`) — 6 features

| Name              | Formula                                         | Rationale                           | Priority |
|-------------------|-------------------------------------------------|-------------------------------------|----------|
| `oi_chg_15`       | log(OI_t / OI_{t−15}) × 100%                    | Positioning flow                    | high     |
| `oi_chg_60`       | log(OI_t / OI_{t−60}) × 100%                    | **Fable: IC −0.219, t−4.5, 8/8 symbols** | **top** |
| `oi_x_mom_60`     | oi_chg_60 × sign(60m return)                    | New positioning vs short-cover      | medium   |
| `funding_chg_15`  | funding_t − funding_{t−15}                      | Short-term positioning stress       | low      |
| `funding_chg_60`  | funding_t − funding_{t−60}                      | Fable: IC +0.095 (fades w/o BTC/ETH)| medium   |
| `funding_z_4h`    | (funding_t − 4h_mean) / 4h_sd                   | Extreme-funding contrarian signal   | medium   |
| `premium_z_4h`    | (premium_t − 4h_mean) / 4h_sd                   | Mark/oracle divergence              | medium   |

## Price (`features/price.py`) — 10 features (single-symbol)

| Name              | Formula                                           | Rationale                     | Priority |
|-------------------|---------------------------------------------------|-------------------------------|----------|
| `mom_5/15/60/240/1440` | log(c_t / c_{t−w}) / (σ × √w)                 | Vol-normalized momentum       | medium   |
| `rv_15`           | rolling(15).std(r)                                | Classical realized vol        | high     |
| `bipower_15/60`   | √((π/2) × Σ|r_{i−1}|×|r_i| / w)                   | Jump-robust vol               | high     |
| `jump_share_60`   | max(RV² − BPV², 0) / RV²                          | Discontinuity flag            | medium   |
| `eff_60`          | |net 60m move| / Σ|r|                             | Trend quality / efficiency    | medium   |
| `vwap_dev_60`     | log(c/vwap_60) / (σ × √60)                        | Mean-reversion anchor         | low      |

## Cross-asset (`features/price.py::compute_cross_asset`) — 3 features

Computed with BTC as leader (configurable).

| Name            | Formula                                                              | Rationale                            |
|-----------------|----------------------------------------------------------------------|--------------------------------------|
| `beta`          | Shrunk (0.7·β̂ + 0.3·1.0), β̂ from EW cov/var, hl=96 bars            | Current sensitivity to BTC           |
| `resid_60`      | 60m sum of (r_self − β × r_lead)                                     | Idiosyncratic 1h move                |
| `resid_240`     | 240m cumulative residual                                             | Idiosyncratic 4h move                |
| `xs_rank_60`    | cross-sectional 60m-return rank, [−0.5, +0.5]                        | Relative strength vs universe        |

## Target (`features/compose.py::build_target`)

```
y_t = clip( log(close_{t+1+h} / close_{t+1}) / (σ_t × √h),  ±4 )
```

- `h` горизонт в минутах (config: 15, 30, 60). Fable: 60-120m для break-even IC.
- `σ_t` = rolling 60-min std 1-min returns (exclude current).
- Shift +1 to prevent lookahead (feature at t decides at t+1).
- Clip ±4σ чтобы outliers не доминировали Huber loss.

## Training pipeline (`models/train.py`)

- **CV:** Purged walk-forward (5d train, 1d test, 60min purge).
- **Stage 0:** Spearman rank IC per feature (sanity check).
- **Stage 1:** Ridge regression, α=10, sklearn if available else numpy fallback.
- **Stage 2:** LightGBM Huber (depth=3, large leaves) — optional, needs lgbm package.

**Fable success criteria:**
- Daily rank IC t-stat > 3 (after Bonferroni correction for ~50 trials).
- Decile spread (top10% − bottom10%) > 10 bps to clear 7.3 bps round-trip cost.

## What's NOT in here yet

- **L1 Cont-OFI** — awaits `bbo_*.parquet` which collector now subscribes (A4).
  Formula: `e_n = 1[Pb_n≥Pb_{n-1}]·qb_n − ... − 1[Pa_n≤Pa_{n-1}]·qa_n + ...`
  Compute on successive bbo events, aggregate to 1/5m.
- **VPIN / toxicity** — low priority per Fable, unsigned.
- **Liquidations** — HL public feed absent; defer to Binance `!forceOrder@arr`.
- **Options-implied skew / IV-RV spread** — only BTC/ETH on Deribit, separate collector.

## Updating this doc

If you add/remove/rename a feature, update:
1. The relevant table above.
2. `research/features/compose.py::build_features` if adding a new module.
3. `research/models/train.py` feature_cols list stays dynamic (auto-picks all from X).
