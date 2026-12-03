# GAPS — что не доделано и как это бьёт

### B2 (deferred) — per-trade-tick exit (event-driven)
**Status:** отложено в пользу B1 (5s cadence) — Fable замерил +15.5 bps/trade для 30s→5s,
переход 5s→event-driven даст ещё +1-2 bps ценой сильной связности market_state ↔ strategy.
**Fix в будущем:** добавить callback-registry `market_state.on_trade(symbol, cb)` + в strategy
подписать `_manage_open_position` с throttle 500ms (anti-thundering herd на BTC/HYPE).



Хорошо видимые пробелы после итогового запуска. Ранжированы по важности.

## Critical (без них paper/live даст неполный результат)

### 1. CVD строится только из live trade feed
**Симптом:** сигнал `cvd_div` будет 0 часами, пока не накопится история агрессивных сделок.
**Причина:** warmup тянет только candle history через REST, а CVD считается из trade-tick'ов (buy/sell aggressor). REST'ом Hyperliquid trade history получить можно, но мы этого не делаем.
**Fix:** добавить `warmup_trades()` — качать последние 24-48 часов trades и прогонять через `ingest_trade`. ~30 минут работы.
**Workaround:** сейчас CVD оживёт через 6-12 часов живого feed.

### 2. Liquidations stream — отключено сознательно ⚠️
**Статус (B2):** `enabled.liq_hunt: false` в default.yaml.
**Причина:** Hyperliquid не публикует публичный liquidation feed. WS каналы
только `trades`, `l2Book`, `allMids`, `candle`, `userEvents`. `userEvents`
содержит `liquidation` события **только для твоего кошелька**.
**Варианты переподключения:**
- (A) Binance `!forceOrder@arr` WS — публичный feed всех футурес-ликвидаций
  на Binance. Отдельное WS соединение, нормализация в `Liquidation`, ingest.
  Это даёт **прокси** для крипто-ликвидаций в целом (BTC/ETH/SOL торгуются
  похоже на двух биржах, корреляция по cascades очень высокая).
- (B) Bybit `liquidation.{symbol}` public WS — аналогично.
- (C) Hyperliquid `userEvents` — ограничено собственным кошельком, не для
  открытия «охоты» по рынку.
**Что выбрать:** (A) Binance — ~2 часа работы отдельным executor'ом.
Код сигнала (`signals/liq_hunt.py`) и store (`data/liquidations.py`) уже
готовы — нужен только второй WS pump в main.py.

**Статус V2 (2026-12-04):** вместо ленты ликвидаций — сигнал `liq_map`:
уровни ликвидации берутся заранее из публичного `clearinghouseState` по всем
известным адресам (`src/data/position_ledger.py`, `src/data/ledger_poller.py`),
факт ликвидации подтверждается повторным опросом адреса. Проверено 2026-12-04:
WS-подписка `{"type":"liquidations"}` отклоняется биржей (`Error parsing JSON
into valid websocket request`). `liq_hunt` остаётся выключенным. Описание,
критерии остановки и команды запуска — `research/STRATEGY_V2.md`.

### 3. Persistence open позиций
**Симптом:** при рестарте процесса все open positions теряются из памяти.
**Причина:** `state_snapshots` пишет только equity, не позиции. `positions` таблица в schema.sql есть, но никто туда не пишет.
**Fix:** при open записывать в `positions`, при close удалять; при старте читать → заполнять `state.positions`.
**Workaround (live):** вручную не рестартить процесс, пока открыты позиции. Для paper — не критично, потери только симулированные.

## Important (деградация качества, не сломанность)

### 4. ATR-стопы не настоящие ATR
**Симптом:** stop_pct = `atr_mult_stop / 100` = 2%. Это фиксированный процент, не адаптивный.
**Правильно:** считать ATR(14) по 1h свечам, stop = entry ± 2×ATR.
**Fix:** 15 минут — добавить метод `market_state.atr(symbol, period)`, использовать в `_manage_open_position`.

### 5. Нет persistence trade history для веб
**Симптом:** `/api/trades` показывает только текущие записи БД. После рестарта всё остаётся, но tab pages, filtering, экспорт — не реализованы.
**Fix:** добавить `/api/trades?from=...&to=...&symbol=...`, UI для просмотра истории.

### 6. Scheduler не имеет reconcile task
**Симптом:** у live mode локальный state может разъехаться с биржевым (частичный fill, ручная отмена).
**Fix:** `reconcile_positions` каждые 5 минут вызывает `adapter.get_positions()`, сверяет с `state.positions`, при расхождении — pause + alert.

### 7. Логи не пишутся в файл
**Симптом:** всё в stdout, пропадает при рестарте.
**Fix:** добавить logging config с `logs/trader.log` rotating handler. ~5 минут.

## Nice-to-have (improvements)

### 8. Backtest engine не тестирован end-to-end на реальной истории
**Симптом:** `fetch_history → backtest run` может упасть на schema mismatch.
**Fix:** скачать 1 месяц BTC + прогнать `run()`, починить что сломается. 30-60 минут.

### 9. jinja2 + python3.14 incompat
**Симптом:** я обошёл templates через чистый static HTML + API. Работает, но menь гибкости в серверной рендеринге.
**Fix:** когда jinja2 выпустит патч или перейти на другой renderer. Низкий приоритет.

### 10. Логика duplicated между composite.evaluate и backtest.engine
**Симптом:** если починишь баг в `_manage_open_position`, нужно продублировать в `engine.py`.
**Fix:** вынести exit-логику в shared helper. ~20 минут.

### 11. Конфиг editor не подкрашивает валидационные ошибки
**Симптом:** если ввёл невалидное значение, UI просто покажет alert('error').
**Fix:** inline validation с подсветкой поля. ~30 минут.

### 12. Order book апдейты — полные snapshots (подтверждено)
**Статус (B8):** Hyperliquid в `l2Book` канале шлёт полный top-N snapshot
каждое обновление (документированное поведение API). `apply_snapshot` покрывает
весь feed, `apply_update` не нужен. Комментарий добавлен в `_book_pump`.
**Если HL сменит формат** — парсер в `_extract_book` надо будет расширить под
`{side, price, size}` события и вызвать `market_state.ingest_book_update(...)`.

### 13. Нет health/ready endpoint для docker
**Симптом:** `docker-compose up` не знает когда app готов обслуживать.
**Fix:** `GET /healthz` → 200, `GET /readyz` → проверяет adapter + db.

## Summary по готовности

| Режим | Готовность | Что нужно до запуска |
|---|---|---|
| `backtest` | 80% | один round-trip `fetch_history → run` для валидации |
| `paper` | 90% | CVD warmup, liq_hunt отключить или подключить |
| `live` | 40% | Фаза 6 (EIP-712 signing) + persistence + reconcile + ATR |
