# LOOP_PROMPT — perp_lab gap fixes

Ты — Толик, работаешь в /home/alex/perp_lab. Фазы 1-5 завершены, paper
mode работает с warmup и exit-логикой. Задача — закрыть все пункты из
GAPS.md: Critical, Important, Nice-to-have.

## Жёсткие правила

1. Никаких stub'ов. Pass / TODO / NotImplementedError запрещены.
2. **Перед каждой итерацией:** читать `PROGRESS.md` (где сейчас стоим)
   и `GAPS.md` (что чинить).
3. **После каждого фикса:** `py_compile` изменённые файлы, если можно —
   прогнать рабочий smoke-test (запустить server и проверить).
4. **Обновлять PROGRESS.md после каждой итерации.** Переносить
   завершённый пункт из GAPS.md в PROGRESS.md.
5. Не менять публичные интерфейсы без обновления ARCHITECTURE.md.

## Порядок работ (строго по этому порядку)

### Critical (всегда первым)

**C1. CVD warmup — history trades**
- Добавить в `src/data/warmup.py` функцию `warmup_trades(market_state, symbols, hours=24)`.
- Hyperliquid REST endpoint `userFills` требует кошелёк. Публичный trade history: через `candleSnapshot` его нет, но есть `recentTrades` через POST `info` с `{"type": "recentTrades", "coin": "BTC"}`.
- Нормализовать как в live-pump'е и прогнать через `market_state.ingest_trade`.
- Вызвать из `main.run_live` после `warmup_all` + `fetch_initial_funding`.

**C2. Liquidations stream — реальная реализация**
- Hyperliquid публикует ликвидации через WS канал `allMids` + отдельный `userEvents` для своего кошелька; для публичного liq feed используется `explorerEvents` (research).
- Если недоступно без ключа — упростить: `enabled.liq_hunt: false` в default.yaml и зафиксировать в GAPS.md как сознательное отключение.
- По факту приоритет №2: отключение и фиксация занимает 5 минут.

### Important

**I1. ATR-based stops**
- Добавить метод `market_state.atr(symbol, period=14, timeframe="1h")` — классический Wilder ATR из True Range.
- В `composite._manage_open_position` заменить `atr_mult_stop / 100` на `atr_value / price` × mult.
- Fallback на 2% если ATR == 0 (мало данных).

**I2. reconcile_positions scheduler task**
- В `src/main.register_scheduler_tasks` добавить `reconcile_positions` каждые 300с.
- Вызывает `adapter.get_positions()`, сравнивает с `state.positions` по символам.
- Если расхождение > 10% notional или отсутствует/лишняя позиция → `state.kill(reason="reconcile_mismatch")` + Telegram alert.
- В `paper` mode пропускать (SimExecutor всегда возвращает `[]`).

**I3. Логи в файл**
- Добавить в `main.run_live` стандартный `logging.basicConfig` с
  `logs/trader.log`, RotatingFileHandler 10MB × 5 файлов.
- Заменить `print(...)` в hot loops на `log.info/warning/error`.
- Приоритет: только в `src/main.py` и `src/strategy/composite.py`.
  Остальные `print` — потом.

### Nice-to-have

**N1. Backtest E2E validation**
- `python -m scripts.fetch_history --from 2026-11-01 --to 2026-12-01 --symbols BTC --timeframe 1h`.
- `python -m src.backtest.engine` call с теми же датами.
- Починить то что сломается на schema mismatch.

**N2. Refactor exit logic**
- Вынести `_manage_open_position` в `src/strategy/exit_rules.py` или
  shared helper.
- backtest/engine.py использует inline close logic — тоже через новый helper.
- Проверить что оба пути дают одинаковый результат на одном тестовом сценарии.

**N3. Order book incremental updates**
- Проверить какие именно сообщения шлёт Hyperliquid в `l2Book` канале:
  всегда ли snapshot, или есть diff'ы. Записать в комментарий / GAPS.md.
- Если diff — добавить `apply_update` путь в main.py `_book_pump`.
- Если всегда snapshot (наш случай) — обновить комментарий в коде.

## Критерий завершения loop'а

- Все C/I/N пункты либо выполнены, либо осознанно закрыты (с записью в
  GAPS.md что и почему).
- `python -m src.main --mode paper` запускается, не падает 10 минут,
  warmup проходит, signals_history растёт.
- Backtest `run()` отрабатывает без exceptions на одном месяце BTC.
- Все `py_compile` зелёные.
- PROGRESS.md финальный.

## Pacing

- 60s между итерациями.
- Одна итерация = один пункт (C1, C2, I1, I2, I3, N1, N2, N3).
- Если застрял на 3 подряд noop — писать в ISSUES.md и остановить.

## Старт

Первая итерация: прочитать GAPS.md целиком (ещё раз), прочитать
PROGRESS.md, выбрать C1 → реализовать `warmup_trades`.
