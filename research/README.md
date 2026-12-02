# research — Phase 1: ML-powered alpha pipeline

Цель фазы 1: перейти с "классические TA-сигналы с ручными весами" на
"микроструктурные признаки + ML-модель с walk-forward переобучением".

Параллельно с этим `src/main.py --mode paper --config config/scalp.yaml`
продолжает крутиться и собирать реальные данные в SQLite. Эти данные
станут training set для первой ML-модели.

## Структура

```
research/
├── README.md                  # этот файл
├── data/                      # сбор и хранение tick-level данных
│   ├── collector.py           # WS → parquet, long-running
│   ├── schema.md              # документация колонок и форматов
│   └── (gitignored) ticks/    # parquet партиции по дням
├── features/                  # feature engineering библиотека
│   ├── microstructure.py      # OFI, trade intensity, aggressive volume ratio
│   ├── book_features.py       # bid/ask imbalance decay, spread stability
│   ├── momentum.py            # multi-tf returns, ewma slopes
│   ├── cross_asset.py         # spread BTC vs ETH ratio z-score, lead-lag
│   └── compose.py             # сборщик всех признаков в single DataFrame
├── models/                    # ML training / inference
│   ├── train.py               # lightgbm/catboost с cross-validation
│   ├── walk_forward.py        # weekly re-training с rolling window
│   ├── (gitignored) weights/  # сохранённые модели (pickle)
│   └── inference.py           # загрузка модели + prediction в live pipeline
├── backtests/                 # отдельные бэктест-прогоны с метриками
│   └── (gitignored) results/
└── notebooks/                 # exploration / debug (optional, для меня)
```

## План по дням

### День 1 (сегодня) — foundation
- [x] scaffold directory structure
- [ ] `data/collector.py` — WS-коллектор trades + book snapshots в parquet
- [ ] `data/schema.md` — документация формата parquet
- [ ] запустить collector в фоне на 24 часа

### День 2-3 — feature library
- [ ] `features/microstructure.py` — 15-20 признаков:
  - Order Flow Imbalance (OFI) на 1m / 5m / 15m
  - Trade intensity ratio (buy_count / total_count)
  - Aggressive volume ratio (hit-the-bid vs lift-the-offer)
  - Realized volatility 15m / 1h / 4h
  - Return skew/kurtosis на окнах
- [ ] `features/book_features.py` — 10-15 признаков:
  - Spread width / mid, его rolling std
  - Imbalance top-5, top-20, top-50 уровней
  - Depth asymmetry (сумма bid объёма / сумма ask объёма)
  - Decay rate imbalance (как быстро имбаланс затухает)
- [ ] `features/momentum.py` — 10 признаков:
  - Log-returns 5m / 15m / 1h / 4h / 24h
  - EMA slopes на нескольких периодах
  - Momentum reversal signals
- [ ] `features/cross_asset.py` — 10 признаков:
  - BTC lead-lag correlation на 5m / 15m / 1h
  - Spread z-score к BTC
  - Relative strength vs equal-weighted basket

### День 3-4 — target + training
- [ ] `models/train.py`:
  - Target: forward_return(30m) — лог-доходность через 30 минут
  - Binarize: label = +1 if forward_return > 0.5×ATR, -1 if < -0.5×ATR, 0 otherwise
  - Model: lightgbm classifier (multinomial 3 classes)
  - CV: time-series split 5 folds (walk-forward)
  - Metrics: AUC per class, Sharpe на signal, info coefficient

### День 4-5 — integration
- [ ] `models/inference.py` → loader модели в live pipeline
- [ ] Новый сигнал `src/signals/ml_predictor.py` — обёртка над inference
- [ ] Combiner weight 0.4-0.5 на ml_predictor, остальные классические → baseline
- [ ] Hot-reload новой модели через `models/weights/latest.pkl`

## Критерий успеха Фазы 1

- Model train выдаёт **test AUC > 0.55** на forward 30m return.
- Backtest на 2 неделях данных показывает **Sharpe > 1.2** и **profit factor > 1.3**.
- Paper live неделю: **winrate > 52%**, matожидание не уйти в минус.

Если метрики ниже — значит features слабые → итерируем библиотеку признаков.

## Что из текущей системы переиспользуется

- `src/data/market_state.py` — ingest методы годятся для online inference.
- `src/strategy/composite.py` — orchestrator остаётся, подключим ml_predictor.
- `src/risk/*` — gates остаются без изменений.
- `src/execution/*` — router / maker / twap остаются.
- `src/backtest/engine.py` — переиспользуем для evaluation новой модели.

ML-часть — **дополнение**, не замена.
