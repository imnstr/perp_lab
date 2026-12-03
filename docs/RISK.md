# Risk Management

Это важнее сигналов. Хороший сигнал без risk management сольёт депозит
за одну серию неудач. Плохой сигнал с хорошим risk management выживает
дольше чем положено.

## Слой 1 — Sizing

### Kelly fraction

Полный Kelly:
```
f* = (p × b − q) / b
```
где `p` = probability win, `q` = 1 − p, `b` = avg_win / avg_loss.

На практике — **fractional Kelly** (0.25 × f* или 0.5 × f*). Полный Kelly
слишком агрессивный и рассчитан на известные вероятности, а у нас оценки.

### Volatility adjustment

Текущая realized volatility делится на историческую median:
```
vol_adj = median_vol / max(current_vol, median_vol × 0.5)
```

- `vol_adj = 1.0` при нормальной волатильности.
- `vol_adj = 0.5` при 2× нормальной (режем размер пополам).
- `vol_adj = 0.33` при 3× нормальной.

### Formula

```
position_size = base_size × conviction × kelly_frac × vol_adj
```

где:
- `base_size` = баз. размер в % от капитала (конфиг, default 2%).
- `conviction` ∈ [0.4, 1.0] (меньше 0.4 — не входим).
- `kelly_frac` ∈ [0.1, 0.5].
- `vol_adj` ∈ [0.33, 1.0].

**Пример:** $1000 капитал, conviction=0.7, kelly=0.3, vol_adj=1.0.
Position = 1000 × 0.02 × 0.7 × 0.3 × 1.0 = $4.2 notional на 1× leverage.
С 5× leverage = $21 notional.

## Слой 2 — Risk Gates

Каждый gate может блокировать вход или форсировать выход.

### Drawdown gate

- **Daily DD gate:** если daily PnL < -3% → закрыть все позиции, pause до
  00:00 UTC.
- **Weekly DD gate:** если weekly PnL < -10% → pause до monday 00:00 UTC.
- **Total DD gate:** если equity < 70% peak equity → emergency stop
  требующий manual acknowledgement.

Все пороги — в `config/default.yaml` под `risk.drawdown`.

### Volatility gate

- `current_vol / median_vol > 2.5` → position size × 0.5.
- `current_vol / median_vol > 4.0` → full stop, pause 1h, re-evaluate.

### Correlation gate

Если уже есть открытая позиция на инструменте с корреляцией >0.75 к новому:
- `new_size = raw_size × (1 - 0.5 × corr)`.
- При 2+ коррелирующих позициях — блок полностью.

Цель — не удваивать риск под видом diversification.

### Funding spike gate

Если funding rate подпрыгнул >0.1% за один interval (обычно = крупный
flow от insider'а):
- Pause новые входы на 2 intervals (16 часов) на этом инструменте.
- Существующие позиции не трогаем.

### Open position cap

- Максимум 3 параллельных позиции.
- Максимум 20% капитала в одной позиции (по notional).
- Максимум 60% капитала в total open positions.

## Слой 3 — Stop & Take

### Static stop
Default: 2 × ATR(14) 1h от входа.

### Trailing stop
Активируется когда позиция +1.5 × ATR от входа:
- Trail на 1 × ATR ниже peak для лонга / выше trough для шорта.

### Take profit
Default: 3 × ATR от входа. Частичный выход (50%) на 2 × ATR + runner.

### Time stop
Если позиция не достигла +0.5 × ATR за 4 часа — закрыть. Signal устарел.

## Слой 4 — Emergency Kill Switch

Доступен через веб UI и через `POST /kill-switch`:
- Отменяет все open orders.
- Закрывает все позиции market order'ом.
- Выставляет `trading_enabled = false` в state.
- Отправляет Telegram alert.

Автоматически срабатывает при:
- Total DD < -20% от starting equity.
- Exchange API вернул 3+ подряд error 500.
- Clock drift между локальным временем и биржевым > 5 секунд.
- Reconciliation на старте обнаружил mismatch позиций.

Reactivation — только через UI с подтверждением.

## Слой 5 — Observability алерты

Telegram push на:
- Drawdown gate trigger.
- Kill switch trigger.
- Position opened / closed с размером > `alert.position_threshold`.
- PnL day > `alert.pnl_threshold` (положительный И отрицательный).
- API error rate > `alert.error_rate_threshold`.
- Config change через UI (чтобы знать кто что поменял).

## Параметры по умолчанию

В `config/default.yaml`:

```yaml
risk:
  base_size_pct:       2.0      # % капитала на позицию
  kelly_fraction:      0.3
  max_concurrent:      3
  max_notional_pct:    60       # % капитала в total open positions
  per_position_cap_pct: 20

  drawdown:
    daily_pct:         3.0
    weekly_pct:        10.0
    total_pct:         30.0

  volatility:
    soft_multiple:     2.5      # × median → size cut
    hard_multiple:     4.0      # × median → full pause

  correlation:
    threshold:         0.75
    reduction_factor:  0.5

  stop:
    atr_mult_stop:     2.0
    atr_mult_take:     3.0
    atr_period:        14
    trailing_trigger:  1.5
    trailing_dist:     1.0
    time_stop_hours:   4

alerts:
  position_threshold:  100        # USD notional
  pnl_threshold:       20         # USD per day
  error_rate_threshold: 0.1       # 10% errors
```

## Rule of thumb

Risk management должен быть **скучным**. Если он эмоционально возбуждает —
он плохо настроен. Задача — чтобы в хороший день ты заработал меньше чем
мог, а в плохой день потерял меньше чем могли. Это называется asymmetric
risk и это единственный способ выжить долго.
