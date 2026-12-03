# Архитектура

## Принцип

Event-driven, asyncio-based, одна общая shared-state со строгим доступом
через locks. Все компоненты независимы и общаются через **event bus**.

## Поток данных

```
                     ┌─────────────────────────────────────────┐
                     │          EXCHANGE WEBSOCKETS            │
                     │   (candles, trades, book, funding, liq) │
                     └────────────────┬────────────────────────┘
                                      │
                                      ▼
                            ┌──────────────────┐
                            │    EVENT BUS     │
                            │  asyncio.Queue   │
                            └────────┬─────────┘
                                     │
          ┌──────────────┬───────────┼─────────────┬──────────────┐
          ▼              ▼           ▼             ▼              ▼
      ┌────────┐   ┌──────────┐ ┌────────┐  ┌────────────┐  ┌──────────┐
      │ Candle │   │ CVD calc │ │ Funding│  │ Liquidation│  │ Book     │
      │ Store  │   │          │ │ Store  │  │ Stream     │  │ Snapshot │
      └───┬────┘   └────┬─────┘ └───┬────┘  └────┬───────┘  └────┬─────┘
          │             │           │            │               │
          └─────────────┴───────────┴────────────┴───────────────┘
                                     │
                                     ▼
                         ┌──────────────────────┐
                         │   SIGNAL ENGINE      │
                         │ (EMAregime, CVDdiv,  │
                         │  FundBias, LiqHunt,  │
                         │  BookImb, CorrBrk)   │
                         └──────────┬───────────┘
                                    │  signals: {name: value, ...}
                                    ▼
                         ┌──────────────────────┐
                         │      COMBINER        │
                         │ weighted ensemble    │
                         └──────────┬───────────┘
                                    │  conviction ∈ [-1, +1]
                                    ▼
                         ┌──────────────────────┐
                         │     RISK GATES       │
                         │ (DD, Vol, Corr, Fnd) │
                         └──────────┬───────────┘
                                    │  allowed_size, direction
                                    ▼
                         ┌──────────────────────┐
                         │      SIZER           │
                         │ Kelly fraction       │
                         └──────────┬───────────┘
                                    │  target_size
                                    ▼
                         ┌──────────────────────┐
                         │     EXECUTOR         │
                         │ (Maker/Iceberg/TWAP) │
                         └──────────┬───────────┘
                                    │
                                    ▼
                         ┌──────────────────────┐
                         │      STORAGE         │
                         │   SQLite WAL mode    │
                         └──────────┬───────────┘
                                    │
                                    ▼
                         ┌──────────────────────┐
                         │      WEB UI          │
                         │   FastAPI + HTMX     │
                         └──────────────────────┘
```

## Модули

### `src/core/`
- **`event_bus.py`** — asyncio pub/sub. Каждый источник публикует события
  (`Candle`, `TradeTick`, `BookSnapshot`, `FundingTick`, `Liquidation`),
  подписчики читают независимо.
- **`scheduler.py`** — периодические задачи (переобучение весов раз в час,
  snapshot state раз в минуту, rebalance позиций раз в 5 минут).
- **`state.py`** — shared state с asyncio.Lock. Текущие позиции, open
  orders, PnL tracker, risk flags.

### `src/exchanges/`
- **`base.py`** — абстрактный `ExchangeAdapter` с интерфейсом
  `place_order()`, `cancel_order()`, `get_positions()`, `subscribe_book()`,
  `subscribe_trades()`, `subscribe_funding()`, `subscribe_liquidations()`.
- **`hyperliquid.py`** — реализация через hyperliquid-python-sdk + raw ws.
- **`bybit.py`** — через pybit + ws v5.

### `src/data/`
- **`candles.py`** — rolling candle buffer per timeframe (1m, 5m, 15m, 1h,
  4h, 1d), построение из raw ticks.
- **`orderbook.py`** — L2 снапшот + apply updates, расчёт imbalance.
- **`funding.py`** — хранение funding history, расчёт spike detection.
- **`liquidations.py`** — stream + cascade detection (>N liq в окно T).
- **`cvd.py`** — cumulative volume delta, EMA-smoothing.

### `src/signals/`
- **`base.py`** — `Signal` abstract: `.compute(state) -> float ∈ [-1, +1]`.
- Один файл на сигнал. Каждый не знает ничего про другие — pure function
  от state'а.

### `src/risk/`
- **`sizing.py`** — Kelly fraction + vol-adjusted sizing.
- **`gates.py`** — drawdown, volatility, correlation, funding spike gate.
- **`correlation.py`** — rolling корреляции между активами.

### `src/execution/`
- **`router.py`** — выбирает стратегию (maker/iceberg/twap/market) по
  размеру и срочности.
- **`iceberg.py`**, **`twap.py`** — реализации.

### `src/strategy/`
- **`composite.py`** — оркестратор: берёт сигнал, прогоняет через гейты,
  вычисляет size, передаёт в executor. Это **единственный** модуль который
  видит все слои сразу.

### `src/backtest/`
- **`engine.py`** — replay engine, подаёт исторические события в тот же
  event bus и тот же composite strategy. Разница только в executor'е
  (симулированный с slippage model).

### `src/web/`
- **`server.py`** — FastAPI app. Подключена к shared state через read-only
  view. Отдаёт HTMX-страницы.
- **`ws.py`** — WebSocket для live push (PnL, сигналы, позиции).
- **`routes.py`** — `GET /`, `GET /trades`, `POST /config/update`,
  `POST /kill-switch`, `POST /strategy/toggle/{name}`.

### `src/storage/`
- **`db.py`** — aiosqlite wrapper, WAL mode (write-ahead log для
  concurrent read + write).
- **`schema.sql`** — таблицы: `trades`, `positions`, `signals_history`,
  `state_snapshots`, `config_history`.

### `src/alerts/`
- **`telegram.py`** — через aiogram, отправка в заданный chat_id.
  Триггеры: drawdown breach, large PnL, exchange error, config change.

## Hot-reload конфига

Два пути:

1. **File watcher.** `watchdog` на `config/default.yaml`. При изменении
   файла — event `ConfigChanged`, все подписчики (combiner, risk gates,
   sizer) перечитывают свои секции из нового конфига. Атомарная замена
   через `shutil.move` временного файла.

2. **Web UI direct.** `POST /config/update` с JSON patch. Panel применяет
   патч к in-memory config, валидирует schema, затем пишет в файл
   (→ file watcher тоже увидит, но idempotent). Старые значения сохраняются
   в `config_history` для отката.

**Что нельзя менять в рантайме:** список активных пар, endpoint биржи,
database path. Эти требуют рестарта и помечены `freeze_on_boot: true` в
schema.

## Rebuild на старте

При запуске:
1. Load `.env` + `config/default.yaml`.
2. Init storage, run migrations.
3. Load last state snapshot (если был crash).
4. Reconcile positions с биржей (API `get_positions`) — если на бирже
   открыта позиция, которой нет в local state, либо наоборот — paused
   mode, алерт в Telegram, ждать manual acknowledgement через UI.
5. Subscribe на все ws-каналы.
6. Start event loop.
