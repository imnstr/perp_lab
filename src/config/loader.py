from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path
from typing import Any, Callable

import yaml
from pydantic import BaseModel, Field


class SignalsCfg(BaseModel):
    enabled: dict[str, bool]
    weights: dict[str, float]
    threshold_entry: float = 0.4


class DrawdownCfg(BaseModel):
    daily_pct:  float = 3.0
    weekly_pct: float = 10.0
    total_pct:  float = 30.0


class VolatilityCfg(BaseModel):
    soft_multiple: float = 2.5
    hard_multiple: float = 4.0
    median_window_days: int = 30


class CorrelationCfg(BaseModel):
    threshold: float = 0.75
    reduction_factor: float = 0.5
    rolling_window_hours: int = 24


class FundingSpikeCfg(BaseModel):
    delta_threshold: float = 0.001
    pause_intervals: int = 2


class RiskCfg(BaseModel):
    base_size_pct:       float = 2.0
    kelly_fraction:      float = 0.3
    max_concurrent:      int   = 3
    max_notional_pct:    float = 60
    per_position_cap_pct: float = 20
    min_notional_usd:    float = 5.0
    drawdown:    DrawdownCfg    = Field(default_factory=DrawdownCfg)
    volatility:  VolatilityCfg  = Field(default_factory=VolatilityCfg)
    correlation: CorrelationCfg = Field(default_factory=CorrelationCfg)
    funding_spike: FundingSpikeCfg = Field(default_factory=FundingSpikeCfg)


class StopsCfg(BaseModel):
    atr_period:        int   = 14
    atr_timeframe:     str   = "1h"
    atr_mult_stop:     float = 2.0
    atr_mult_take:     float = 3.0
    trailing_trigger:  float = 1.5
    trailing_distance: float = 1.0
    time_stop_hours:   float = 4             # fallback если primary_signal неизвестен
    partial_take_frac: float = 0.5
    # D1 (Fable): per-signal time_stop. Fable: corr_break edge gone после 30m,
    # cvd_div/pair_zscore работают 1-3h, oi_change на 60m горизонте.
    time_stop_by_signal: dict[str, float] = Field(default_factory=dict)


class ExecutionCfg(BaseModel):
    default_style:       str = "maker"
    max_slippage_bps:    int = 15
    iceberg_slices:      int = 4
    twap_duration_min:   int = 10
    post_only_retry_cnt: int = 3


class AlertThresholdsCfg(BaseModel):
    position_notional_usd: float = 100
    pnl_day_usd:           float = 20
    error_rate:            float = 0.1


class TelegramCfg(BaseModel):
    enabled: bool = True
    chat_id: int | None = None


class AlertsCfg(BaseModel):
    telegram:   TelegramCfg         = Field(default_factory=TelegramCfg)
    thresholds: AlertThresholdsCfg  = Field(default_factory=AlertThresholdsCfg)


class WebCfg(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8787
    auth_required: bool = False


class StorageCfg(BaseModel):
    db_path:             str  = "perp_lab.db"
    wal_mode:            bool = True
    snapshot_interval_s: int  = 60


class ExchangeCfg(BaseModel):
    name:         str
    endpoint:     str
    ws_endpoint:  str
    freeze_on_boot: bool = True


class CapitalCfg(BaseModel):
    starting_equity_usd: float = 1000
    base_currency: str = "USDC"


class RegimeCfg(BaseModel):
    adx_trend_min:   float = 25
    adx_range_max:   float = 15
    hurst_trend_min: float = 0.55
    hurst_range_max: float = 0.45
    adx_period:      int   = 14
    hurst_window:    int   = 200


class LiqMapCfg(BaseModel):
    """Position ledger + liq_map signal (research/STRATEGY_V2.md).
    `enabled` starts the ledger poller and the shadow book; whether the signal
    may TRADE is controlled separately by signals.enabled.liq_map / weights."""
    enabled:              bool  = False
    trade_ignition:       bool  = False     # ignition is shadow-only unless set
    # ledger / poller
    # clearinghouseState = weight 2 of 1200/min per IP → 10 req/s is the ceiling.
    rate_per_s:           float = 4.0       # steady state: 480 weight/min
    sweep_rate_per_s:     float = 7.0       # cold start only, while unpolled accounts remain: 840
    joint_beta:           float = 0.8       # co-movement of other cross legs, 0 = venue liqPx as is
    seed_min_account_usd: float = 10_000
    seed_max_accounts:    int   = 20_000
    discover_min_usd:     float = 5_000     # traded notional before a new address is polled
    state_path:           str   = "db/ledger_state.json"
    tick_interval_s:      float = 5.0
    snapshot_interval_s:  float = 30.0
    snapshot_retention_days: float = 21.0   # ~8 MB/day of feature rows in the trader DB
    # decision thresholds — mirror of signals.liq_map.LiqMapParams
    sweep_window_s:    int   = 300
    sweep_min_usd:     float = 50_000
    sweep_min_v5:      float = 0.15
    fuel_band_bps:     int   = 100
    exhaust_ratio:     float = 0.5
    disp_sigma:        float = 1.5
    quiet_s:           float = 20
    ignite_band_bps:   int   = 50
    ignite_min_v5:     float = 0.5
    ignite_disp_sigma: float = 1.0
    ignite_recent_s:   float = 60
    min_coverage:      float = 0.30
    max_ledger_lag_s:  float = 20
    hold_s:            float = 180
    cooldown_s:        float = 900


class TrendBookCfg(BaseModel):
    """Trend paper book (research/STRATEGY_V3.md): a separate virtual account
    that follows the one-month trend on `coins`, each sized to the same risk.
    Mirrors strategy.trend_core.TrendParams; nothing here was fitted."""
    enabled:           bool  = False
    equity_usd:        float = 1000.0
    coins:             list[str] = Field(default_factory=list)   # empty = the trader's symbols
    lookback_days:     int   = 28
    vol_days:          int   = 30
    slot_vol:          float = 0.50     # annual vol per coin slot; book vol ≈ 0.75-0.85 x this
    max_slot_leverage: float = 1.5
    band:              float = 0.25
    fee_bps:           float = 5.0      # one-way paper cost: taker 4.5 + spread
    min_trade_usd:     float = 10.0     # venue minimum order value
    tick_interval_s:   float = 300.0


class Config(BaseModel):
    mode:     str
    exchange: ExchangeCfg
    symbols:  list[str]
    capital:  CapitalCfg
    signals:  SignalsCfg
    regime:   RegimeCfg
    risk:     RiskCfg
    stops:    StopsCfg
    execution: ExecutionCfg
    alerts:   AlertsCfg
    web:      WebCfg
    storage:  StorageCfg
    liq_map:  LiqMapCfg = Field(default_factory=LiqMapCfg)
    trend_book: TrendBookCfg = Field(default_factory=TrendBookCfg)


class ConfigLoader:
    """Загружает конфиг, применяет patch'и в рантайме, пишет историю."""

    def __init__(self, path: Path, history_dir: Path):
        self.path = path
        self.history_dir = history_dir
        self.history_dir.mkdir(parents=True, exist_ok=True)
        self._cfg: Config | None = None
        self._subs: list[Callable[[Config], None]] = []
        self._lock = asyncio.Lock()

    def load(self) -> Config:
        with open(self.path) as f:
            raw = yaml.safe_load(f)
        self._cfg = Config.model_validate(raw)
        return self._cfg

    @property
    def current(self) -> Config:
        if self._cfg is None:
            return self.load()
        return self._cfg

    def subscribe(self, cb: Callable[[Config], None]):
        self._subs.append(cb)

    async def apply_patch(self, patch: dict[str, Any]) -> Config:
        async with self._lock:
            current = self.current.model_dump()
            merged  = _deep_merge(current, patch)
            new_cfg = Config.model_validate(merged)

            if current.get("exchange") != merged.get("exchange"):
                raise RuntimeError("exchange has freeze_on_boot=true, cannot change at runtime")
            if current.get("symbols") != merged.get("symbols"):
                raise RuntimeError("symbols has freeze_on_boot=true, cannot change at runtime")

            ts = int(time.time())
            shutil.copy(self.path, self.history_dir / f"config_{ts}.yaml")
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, "w") as f:
                yaml.safe_dump(merged, f, sort_keys=False)
            shutil.move(tmp, self.path)

            (self.history_dir / f"patch_{ts}.json").write_text(json.dumps(patch, indent=2))
            self._cfg = new_cfg

            for cb in self._subs:
                try:
                    cb(new_cfg)
                except Exception as e:
                    print(f"[CFG] subscriber error: {e}")

            return new_cfg


def _deep_merge(base: dict, patch: dict) -> dict:
    out = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | Path = "config/default.yaml") -> Config:
    return ConfigLoader(Path(path), Path("config_history")).load()
