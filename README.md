# perp_lab

Серьёзный торговый движок под Solana/EVM perps (Hyperliquid, Bybit) с
модульной архитектурой: мультисигнальный alpha-engine, многоуровневые
risk-gate'ы, веб-панель для runtime-правок конфига без ребута, встроенный
backtest на той же кодовой базе.

**Не дефолтный grid-бот.** Сюда зашивается edge, который не даёт публичный
софт: микроструктура ордербука, CVD, funding bias, liquidation hunting,
cross-market correlation gates.

## Что делает

1. **Собирает сигналы** из нескольких источников (TA + on-chain + microstructure).
2. **Комбинирует** их через weighted ensemble + regime filter.
3. **Применяет risk-гейты** (Kelly fraction, drawdown gate, correlation gate,
   volatility regime).
4. **Исполняет** через smart router (iceberg / TWAP / post-only maker).
5. **Пишет всё** в SQLite + стримит в веб-панель.
6. **Позволяет менять** конфиг в рантайме через web UI — hot-reload через
   file watcher.

## Быстрый старт

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# заполнить HYPERLIQUID_PRIVATE_KEY, TELEGRAM_BOT_TOKEN

# инициализация БД
python -m scripts.init_db

# paper-trading (без реальных ордеров)
python -m src.main --mode paper

# backtest на исторических данных
python -m src.main --mode backtest --from 2026-06-01 --to 2026-11-30

# live (реальные ордера)
python -m src.main --mode live

# веб-панель — автоматически поднимается на :8787
open http://localhost:8787
```

## Структура

```
perp_lab/
├── README.md               # ты сейчас здесь
├── docs/
│   ├── IDEA.md             # зачем нужен, чем отличается от шаблонных
│   ├── ARCHITECTURE.md     # event-driven ядро, модули, поток данных
│   ├── STRATEGIES.md       # разбор каждого сигнала
│   ├── RISK.md             # Kelly, drawdown gate, correlation gate
│   ├── WEB_PANEL.md        # что в UI, как hot-reload работает
│   └── BACKTEST.md         # тот же код, другой executor
├── config/
│   ├── default.yaml        # дефолтный конфиг (editable из UI)
│   └── example.yaml        # агрессивная и консервативная версии
├── src/
│   ├── core/               # event bus, scheduler, shared state
│   ├── exchanges/          # адаптеры: Hyperliquid, Bybit
│   ├── data/               # candles, orderbook, funding, liquidations
│   ├── signals/            # EMA regime, CVD, funding bias, liq hunt, order flow
│   ├── risk/               # sizing, gates, correlation
│   ├── execution/          # router, iceberg, twap
│   ├── strategy/           # композитная стратегия (combiner + risk + exec)
│   ├── backtest/           # replay engine на candle/tick истории
│   ├── web/                # FastAPI + HTMX панель
│   ├── storage/            # SQLite + схема
│   ├── alerts/             # Telegram уведомления
│   └── main.py             # entrypoint
├── scripts/
│   ├── init_db.py          # создание БД из schema.sql
│   └── fetch_history.py    # скачивание исторических свечей
├── tests/
├── requirements.txt
├── .env.example
├── .gitignore
└── docker-compose.yml      # контейнер + volume для БД + Redis для hot-reload
```

Подробнее — в `docs/ARCHITECTURE.md` и `docs/STRATEGIES.md`.
