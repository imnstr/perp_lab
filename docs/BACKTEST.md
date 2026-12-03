# Backtest

**Главный принцип:** backtest использует ТОТ ЖЕ код что и live. Разница только
в executor'е. Это убивает class of bugs где стратегия работала в бэктесте
и сливала в live из-за look-ahead bias или other разъездов.

## Как устроено

```
┌──────────────────────┐          ┌──────────────────────┐
│  LIVE MODE           │          │  BACKTEST MODE       │
│                      │          │                      │
│  WS feeds            │          │  CSV / parquet       │
│       │              │          │  historical          │
│       ▼              │          │       │              │
│  Event bus           │          │  Replay feeder       │
│       │              │          │       │              │
│       ▼              │          │       ▼              │
│  Signals             │ ← SAME → │  Event bus           │
│       │              │          │       │              │
│       ▼              │          │       ▼              │
│  Combiner            │ ← SAME → │  Signals             │
│       │              │          │       │              │
│       ▼              │          │       ▼              │
│  Risk gates          │ ← SAME → │  Combiner            │
│       │              │          │       │              │
│       ▼              │          │       ▼              │
│  Sizer               │ ← SAME → │  Risk gates          │
│       │              │          │       │              │
│       ▼              │          │       ▼              │
│  LIVE Executor       │          │  SIM Executor        │
│  (real orders)       │          │  (fills w/ slippage) │
└──────────────────────┘          └──────────────────────┘
```

## Replay engine

`src/backtest/engine.py`:
1. Загружает исторические свечи, trades, book snapshots, funding, liquidations
   в chronological order.
2. Публикует их в event bus как если бы они приходили из WS.
3. Все downstream модули работают без изменений.
4. `SimExecutor` вместо live биржи:
   - Проверяет fill через мгновенный matching с book snapshot на момент отправки.
   - Применяет модель slippage: `slip = base_slip + (notional / book_depth) × k`.
   - Применяет commission.

## Скачивание истории

`scripts/fetch_history.py`:
- Скачивает 1-минутные свечи с Hyperliquid/Bybit REST (chunks по 1000).
- Сохраняет в `data/history/{exchange}_{symbol}_{timeframe}.parquet`.
- Делает инкрементальные обновления (merge новых данных).

Для L2 книги и trades нужны отдельные источники — Tardis.dev (платный) или
Coinalyze. На начальном этапе можно без них, только candles + synthetic
book (restore из OHLCV + VWAP).

## Метрики

По завершении backtest выдаётся:

- **Equity curve** с drawdown overlay.
- **Returns distribution** (histogram).
- **Sharpe ratio** (annualized).
- **Sortino ratio** (annualized, downside only).
- **Max drawdown** + duration.
- **Calmar ratio** = CAGR / max DD.
- **Win rate** / **profit factor** / **avg win** / **avg loss**.
- **Average holding time**.
- **Signal contribution** — вклад каждого сигнала в PnL (ablation study:
  reruns с одним сигналом убранным, разница = его вклад).
- **Monthly returns heatmap**.

Экспорт — CSV со всеми trades + JSON с metrics.

## Walk-forward optimization

**Не делаем классический grid search** — overfitting. Вместо этого:

1. Разбиваем историю на N окон по 3 месяца.
2. На окне `i` оптимизируем weights на первых 2 месяцах, валидируем на 3-м.
3. Повторяем для всех окон.
4. Weights, которые стабильно хороши на validation части всех окон — наши.

Это защита от curve-fitting: если веса работают только на одном периоде,
walk-forward это покажет.

## Что НЕ делает backtest

- Не учитывает latency live-биржи (ws delay, API throttling).
- Не учитывает funding payments полностью (упрощённая модель 8h snapshots).
- Не моделирует exchange downtime.
- Не моделирует liquidation cascades на наши позиции (predict-only).

Поэтому результаты backtest — это **upper bound**. В live будет на 20-40%
хуже. Если backtest показывает Sharpe <1.0 — в live уйдёт в минус. Таргет
Sharpe в backtest: 1.5-2.5.

## Запуск

```bash
# скачать историю
python -m scripts.fetch_history --from 2026-01-01 --to 2026-11-30 \
    --symbols BTCUSDT,ETHUSDT,SOLUSDT --timeframe 1m

# запустить backtest
python -m src.main --mode backtest --from 2026-06-01 --to 2026-11-30 \
    --symbols BTCUSDT,ETHUSDT --config config/aggressive.yaml

# или через веб-панель → /backtest → форма
```

Результат — в `backtest_results/{run_id}/` с HTML-отчётом, CSV trades,
JSON metrics.
