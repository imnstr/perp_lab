# Веб-панель

FastAPI backend + HTMX frontend (минимум JS, живой DOM через server-sent
fragments). SQLite как источник правды. WebSocket для push-уведомлений.

## Что видно на панели

### Главная (`/`)

```
┌──────────────────────────────────────────────────────────────┐
│  perp_lab  ·  mode: LIVE  ·  uptime: 2d 14h  ·  [kill]       │
├──────────────────────────────────────────────────────────────┤
│  EQUITY   $1247.33  (+12.4% total  +1.8% today)              │
│  OPEN POSITIONS: 2  ·  TOTAL NOTIONAL: $187                  │
│  DD: -2.1% today  ·  -4.8% week  ·  -8.2% peak               │
├──────────────────────────────────────────────────────────────┤
│  [equity curve chart, last 30 days]                          │
├──────────────────────────────────────────────────────────────┤
│  POSITIONS                                                   │
│  BTC/USDT  LONG   $92   +1.2%   TP@67k  SL@64k  age: 1h12m  │
│  ETH/USDT  SHORT  $95   -0.4%   TP@2.5k SL@2.7k age: 23m    │
├──────────────────────────────────────────────────────────────┤
│  LIVE SIGNALS                                                │
│  BTC: trend +0.3  cvd +0.1  funding -0.2  liq 0.0            │
│       combiner: +0.21  (no entry, threshold 0.4)             │
│  ETH: trend -0.5  cvd -0.3  funding +0.1  liq -0.4           │
│       combiner: -0.48  (short, active)                       │
├──────────────────────────────────────────────────────────────┤
│  RECENT TRADES (last 10)                                     │
│  ...                                                         │
└──────────────────────────────────────────────────────────────┘
```

Обновление через SSE (server-sent events) каждые 2 секунды для equity,
real-time через WS для signals.

### Config editor (`/config`)

Разбит на секции:
- **Signal weights** — слайдеры + числовые поля, сумма abs ≤ 1.0 проверяется
  на клиенте.
- **Risk gates** — пороги drawdown, volatility, correlation.
- **Sizing** — base_size_pct, kelly_fraction.
- **Stops** — ATR multiples, trailing params.
- **Alerts** — пороги Telegram уведомлений.

Каждая секция с кнопкой [Apply]. При нажатии:
1. Клиент валидирует schema.
2. `POST /config/update` с JSON patch.
3. Сервер валидирует, применяет к in-memory config, пишет в
   `config/default.yaml`, записывает diff в `config_history`.
4. Все подписчики на `ConfigChanged` events перечитывают свои секции.
5. Ответ клиенту с новым applied config + timestamp.

**Rollback:** в UI есть `/config/history` со списком изменений, у каждого
кнопка [Revert].

### Strategies toggle (`/strategies`)

Список стратегий с галочками enable/disable:
- `trend_bias` [x]
- `cvd_divergence` [x]
- `funding_bias` [x]
- `liquidation_hunt` [x]
- `book_imbalance` [ ]
- `corr_break` [x]

Disable сигнала = его weight × 0 независимо от конфига. Полезно для быстрого
A/B тестирования.

### Backtest runner (`/backtest`)

Форма:
- Пара: BTC/USDT, ETH/USDT, SOL/USDT (чекбоксы).
- Период: from / to.
- Config: использовать текущий или загрузить preset.

Нажатие Run → запуск `src.backtest.engine.run()` в background task.
Прогресс в WS. По завершении — страница с результатами: equity curve,
Sharpe, max DD, win rate, trade list, exports CSV.

### Logs (`/logs`)

Rolling tail последних 1000 строк из `logs/trader.log`. Фильтр по уровню
(DEBUG/INFO/WARN/ERROR) и по модулю (signals/risk/exec/exchange).

### Kill switch

Красная кнопка в header'е. Диалог подтверждения. По confirm:
`POST /kill-switch` → см. `RISK.md`.

## Hot-reload механика

```
┌─────────────┐         POST /config/update          ┌──────────────┐
│   Browser   │ ───────────────────────────────────▶ │   FastAPI    │
└─────────────┘                                        └──────┬───────┘
                                                              │
                                        ┌─────────────────────┼───────────────────┐
                                        │                     │                   │
                                        ▼                     ▼                   ▼
                              ┌──────────────┐     ┌──────────────┐    ┌──────────────┐
                              │ Validate     │     │ Apply to     │    │ Write to     │
                              │ pydantic     │     │ in-memory    │    │ yaml file    │
                              │ schema       │     │ config       │    │ + history    │
                              └──────────────┘     └──────┬───────┘    └──────┬───────┘
                                                          │                   │
                                                          ▼                   ▼
                                                 ┌──────────────┐    ┌──────────────┐
                                                 │ Publish      │    │ File watcher │
                                                 │ ConfigChanged│    │ confirms     │
                                                 │ event        │    │ matches      │
                                                 └──────┬───────┘    └──────────────┘
                                                        │
                                       ┌────────────────┼────────────────┐
                                       ▼                ▼                ▼
                                ┌────────────┐  ┌────────────┐  ┌────────────┐
                                │ Combiner   │  │ Risk gates │  │ Sizer      │
                                │ reload     │  │ reload     │  │ reload     │
                                └────────────┘  └────────────┘  └────────────┘
```

Каждый компонент владеет своей секцией конфига и реагирует только на
изменения в ней. Если изменился только `signal_weights.trend`, перечитает
только combiner.

## Auth

Веб-панель живёт на localhost по умолчанию. Если нужно открыть на внешний IP:
- Basic auth через переменные окружения (`ADMIN_USER`/`ADMIN_PASS_HASH`).
- Доступ только через HTTPS (Caddy/Traefik reverse proxy).
- Kill switch — отдельный ввод PIN в UI.

## Технический стек

- **FastAPI** — backend.
- **HTMX** — реактивность без React.
- **Chart.js** — equity curve, signals chart.
- **TailwindCSS** (через CDN) — быстрый styling без build step.
- **aiosqlite** — БД.
- **watchdog** — file watcher для hot-reload.
- **pydantic** — schema validation конфига.
