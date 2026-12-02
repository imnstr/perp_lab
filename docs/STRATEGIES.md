# Сигналы

Каждый сигнал — `pure function` от state'а. Выход: `-1..+1`.
Все сигналы независимы, combiner их взвешивает.

## 1. Regime Filter (`src/signals/regime.py`)

Определяет текущий режим рынка. Остальные сигналы применяются в своих режимах.

**Вход:** OHLC 1h, 4h.

**Расчёт:**
- ADX(14) на 4h.
  - ADX > 25 → trending.
  - ADX < 15 → range.
  - ADX 15-25 → transition.
- Hurst exponent на последних 200 свечах 1h:
  - H > 0.55 → persistence (тренд).
  - H < 0.45 → mean-reverting.
  - 0.45-0.55 → random walk.

**Выход:** не -1..+1, а enum: `{trend, range, chop}`. Используется как
modulator для других сигналов.

## 2. Trend Bias (`src/signals/trend.py`)

Включается только в `trend` regime.

**Расчёт:**
- Цена > EMA50 > EMA200 + EMA50 slope > 0 → `+1`.
- Цена < EMA50 < EMA200 + EMA50 slope < 0 → `-1`.
- Смешанная картина → `0`.

**Дополнительный фильтр:** свеча закрылась выше/ниже 20-периодного high/low
(Donchian breakout) — усиление сигнала.

## 3. CVD Divergence (`src/signals/cvd_div.py`)

**CVD** = Cumulative Volume Delta = сумма (buy_volume − sell_volume) по
агрессивным сделкам. Строится в реальном времени из trade feed.

**Divergence:**
- Цена делает higher high, CVD делает lower high → bearish divergence → `-1`.
- Цена делает lower low, CVD делает higher low → bullish divergence → `+1`.

Работает лучше всего на 15m и 1h таймфреймах.

## 4. Funding Bias (`src/signals/funding.py`)

Экстремальный funding = контра-сигнал.

**Расчёт:** rolling median funding rate за 7 дней.
- Текущий funding > median + 2σ → перегрев лонгов → `-0.7`.
- Текущий funding < median − 2σ → перегрев шортов → `+0.7`.
- В пределах 1σ → `0`.

**Нюанс:** на трендовом рынке funding может быть высокий долго без разворота.
Поэтому сигнал сильный только когда regime = `range` или `chop`.

## 5. Liquidation Hunt (`src/signals/liq_hunt.py`)

**Stream liquidations** с Hyperliquid/Bybit:
- Окно 5 минут. Считаем total notional liquidated в каждую сторону.
- Если `long_liq > 3 × avg_15min_long_liq` → cascade longs (все
  перегруженные лонги ликвидировались) → `+0.8` (контра-вход в лонг).
- Аналогично для шорт cascade → `-0.8`.
- Распад сигнала: linear decay за 10 минут.

**Почему работает:** cascade = принудительная продажа которая создаёт
временный дислокейшн. Цена в 65-75% случаев отскакивает за 15-30 минут.

## 6. Order Book Imbalance (`src/signals/book_imb.py`)

**Вход:** L2 orderbook, топ-20 уровней.

**Расчёт:**
- `imb = (bid_vol_top20 − ask_vol_top20) / (bid_vol_top20 + ask_vol_top20)`.
- EMA(imb, период=30 обновлений).
- `imb_ema > 0.3` → сильный bid support → `+0.5`.
- `imb_ema < -0.3` → сильный ask pressure → `-0.5`.

**Защита от spoofing:** если ордер появился и исчез быстрее 2 секунд — не
учитывается.

## 7. Cross-Market Correlation Break (`src/signals/corr_break.py`)

**Вход:** price ratio BTC/ETH + rolling correlation.

**Правило:**
- Rolling correlation BTC-ETH за 1h >0.8.
- За последние 15 минут BTC +2%, ETH +0.2%.
- → ETH отстаёт, подтянется → `+0.5` на ETH.

Аналогично в обратную сторону.

## 8. Combiner (`src/signals/combiner.py`)

Взвешенная сумма:

```
conviction = Σ (weight_i × signal_i × regime_mask_i)
```

Где:
- `weight_i` — конфиг (editable через UI), сумма abs ≤ 1.0.
- `regime_mask_i` — сигнал активен в данном режиме (0 или 1).
- Выход нормализован в `[-1, +1]`.

**Threshold для входа:** `|conviction| > 0.4`.

## Default веса

```yaml
signal_weights:
  trend:         0.25
  cvd_div:       0.20
  funding:       0.15
  liq_hunt:      0.20
  book_imb:      0.10
  corr_break:    0.10
```

Это стартовые значения. Через UI подбираются под текущий рынок.

## Пары и таймфреймы

Основные пары: BTC/USDT, ETH/USDT, SOL/USDT.

Таймфреймы для сигналов:
- Regime: 4h.
- Trend: 1h + 15m.
- CVD div: 15m.
- Funding: 8h (встроено в биржу).
- Liq hunt: 5m rolling.
- Book imb: real-time ws.
- Corr break: 1h rolling.

## Как добавить свой сигнал

1. Создать `src/signals/your_signal.py` со структурой:
   ```python
   class YourSignal(BaseSignal):
       name = "your_signal"
       def compute(self, state) -> float:
           ...
   ```
2. Добавить в `config/default.yaml`:
   ```yaml
   signal_weights:
     your_signal: 0.0  # стартуем с нуля, подбираем через backtest
   ```
3. Регистрация автоматическая через plugin discovery (`src/signals/__init__.py`).
