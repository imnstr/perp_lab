# Идея

## Что это не

- Не grid-бот из 3Commas. Grid работает в боковике, сливает в тренде.
  Публичный grid не имеет regime detection, поэтому в тренде он всегда минусит.
- Не trend-follower на двух EMA. Это стратегия из 1990-х, рынок крипты уже
  научился её сливать через liquidity sweeps.
- Не копипаста Freqtrade-стратегии с гитхаба. Если стратегия публичная —
  её edge уже съели.

## Что это

Модульный engine с несколькими слоями:

### Слой 1 — Alpha (генерация сигналов)

5-7 независимых сигналов, каждый даёт `-1..+1` (-1 = сильный шорт, +1 = сильный
лонг, 0 = нейтрально):

1. **Regime filter** — определяет текущий режим рынка (trend/range/chop) через
   Hurst exponent + ADX + realized volatility. Остальные сигналы включаются
   только в своих режимах.
2. **Trend bias** — EMA 20/50/200 + slope. Включается только в trending regime.
3. **CVD divergence** — расхождение Cumulative Volume Delta с ценой. Один из
   самых надёжных сигналов разворота на крипте.
4. **Funding bias** — экстремальные funding rate (>0.03% или <-0.03% за 8ч)
   как контра-сигнал (толпа перегружена с одной стороны).
5. **Liquidation hunt** — отслеживание liquidation cascades, вход после cascade
   в противоположную сторону (волна паники = ликвидность для разворота).
6. **Order book imbalance** — топ-20 уровней bid vs ask, EMA-сглаживание
   дисбаланса.
7. **Cross-market correlation break** — если BTC дёрнулся а ETH нет (или наоборот),
   отставший догонит.

### Слой 2 — Combiner

Взвешенная сумма сигналов. Веса настраиваются через UI. Защита от overweight
одного источника: hard cap на |weight| ≤ 0.35 на один сигнал.

Выход combiner'а: единое число `-1..+1` = conviction.

### Слой 3 — Risk Gate

Между сигналом и ордером стоят гейты. Любой гейт может блокировать:

- **Drawdown gate.** Если daily PnL < -X% или total DD > -Y% — закрываем всё
  и останавливаем новые входы до next period.
- **Volatility gate.** При realized volatility >2σ исторической — размер позиции
  уменьшается, а при >3σ — торговля приостанавливается.
- **Correlation gate.** Если уже есть открытая позиция на коррелирующем активе
  (BTC/ETH corr >0.8), новая позиция уменьшается на correlation adjustment.
- **Funding spike gate.** Если funding подпрыгнул >0.1% за один interval —
  это обычно значит большой flow от insider'а; подождать 1-2 intervals.

### Слой 4 — Sizing

Kelly fraction (f = edge / odds) с коэффициентом безопасности 0.25-0.5 от
полного Kelly. Размер позиции привязан к conviction:
`size = base_size × conviction × kelly_frac × vol_adjustment`.

### Слой 5 — Execution

- **Post-only maker** для лимитных ордеров — ждём исполнения на нашей цене,
  платим negative fee rebate.
- **Iceberg** для средних сделок — дробим на 3-5 кусков чтобы не светить размер.
- **TWAP** для крупных входов — распределяем по 5-15 минутам.
- **Market tap** — только если иначе упустим момент.

### Слой 6 — Observability

- SQLite с каждой сделкой, сигналом, state snapshot каждую минуту.
- Web UI с live charts (PnL, position size, signal breakdown по времени).
- Prometheus-экспорт для Grafana (опционально).
- Telegram alerts на drawdown breach, large win/loss, API error.

## Почему это даёт edge

Публичные стратегии (готовые боты, GitHub-репозитории) не комбинируют эти
слои. Большинство берёт один индикатор, ставит фиксированный стоп и закрывает
глаза. Edge исчезает за 1-2 месяца.

Edge в комбинации + адаптации:
- Regime detection отключает trend-strategy в чопе.
- CVD divergence ловит развороты за 1-3 свечи до того как они видны на графике.
- Liquidation hunt — доступ к stream liquidations через Hyperliquid/Bybit API,
  это delayed сигнал для розницы, но instantly доступный для бота.
- Correlation gate предотвращает двойной риск.

Ни одна из этих техник не секретная. Edge в том что они работают вместе и
конфиг крутится через UI пока не нашли оптимальный профиль для текущего
рынка.

## Reality check

На $20 это не окупится. На $500-$1000 — начинает работать. На $5000-$10000
это даёт 3-10% в месяц в хороший месяц и -1 до -5% в плохой. Это не Grail,
это ремесло.

$20 используется для:
- Paper trading (валидация логики).
- Live-лайт на 1x плече (обучение, minimum viable testing).
- Backtest на исторических данных (0 депозита).
