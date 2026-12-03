"""Feature engineering библиотека для ML pipeline.

Modules:
- loader       — parquet → 1-min panel DataFrame per symbol
- microstructure — 8 features: OFI, tfi, CVD, VPIN-lite и т.д.
- derivatives  — 3 features: OI change, funding change, premium z
- price        — 7 features: returns, bipower vol, β-residual, xs rank

Use:
    from research.features.loader import load_panel
    from research.features.compose import build_feature_matrix
    panels = load_panel('dumps/latest/parquet/ticks/', symbols=['BTC','ETH',...])
    X, y = build_feature_matrix(panels, horizon_min=15)
"""
