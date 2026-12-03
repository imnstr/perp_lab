# research/data — parquet schema

Партиции: part-файлы на символ на календарный день (UTC) + part-номер.
`trades_BTC_20261202_0000.parquet` — первая порция, `_0001` — вторая и т.д.
Partition стратегия: ParquetWriter пишет каждый flush новой row group,
при реконнекте WS открывается новый part-файл. При смене дня — новый part_0000.
Так писатель append-only, O(1) на flush.

Чтение всего дня:
```python
import glob, pandas as pd
files = sorted(glob.glob('research/data/ticks/trades_BTC_20261202_*.parquet'))
df = pd.concat([pd.read_parquet(f) for f in files])
```

## `trades_{SYMBOL}_{YYYYMMDD}.parquet`

| column | dtype   | значение                                              |
|--------|---------|-------------------------------------------------------|
| ts     | float64 | unix seconds (с миллисекундной точностью)             |
| price  | float64 | цена сделки                                            |
| size   | float64 | размер в базовой монете                                |
| side   | string  | `"buy"` = aggressor hit the ask, `"sell"` = hit bid   |

## `book_{SYMBOL}_{YYYYMMDD}.parquet`

Hyperliquid шлёт полный top-N snapshot на каждое обновление книги (не
инкрементальные diff'ы). Мы сохраняем **агрегаты** снапшота — не каждый
уровень, а те признаки что нужны для features.

| column       | dtype   | значение                                        |
|--------------|---------|-------------------------------------------------|
| ts           | float64 | unix seconds                                     |
| best_bid     | float64 | лучшая цена покупки                              |
| best_ask     | float64 | лучшая цена продажи                              |
| mid          | float64 | (bid + ask) / 2                                  |
| spread_bps   | float64 | (ask - bid) / bid × 10000                        |
| bid_vol_5    | float64 | суммарный объём на 5 лучших bid-уровнях          |
| ask_vol_5    | float64 | то же для ask                                    |
| bid_vol_20   | float64 | суммарный на 20 bid                              |
| ask_vol_20   | float64 | суммарный на 20 ask                              |
| imb_5        | float64 | (bv5 - av5) / (bv5 + av5), диапазон [-1, +1]    |
| imb_20       | float64 | то же для 20 уровней                             |

## Объёмы

Ориентировочно:
- `trades`: BTC шлёт ~100-500 trades/час на HL. За сутки ~5-10k строк.
  8 пар × 10k × 7 дней ≈ 560k строк в parquet = ~15-30 MB.
- `book`: snapshots приходят ~каждую секунду когда рынок активен.
  86400/день × 8 пар = 700k строк/день = ~30 MB/день.

За 2 недели сбора на 8 парах: ~400-500 MB parquet. Нормально для ML
training set.

## Как читать

```python
import pandas as pd
import glob

# Все trades BTC за последнюю неделю
files = sorted(glob.glob('research/data/ticks/trades_BTC_*.parquet'))
df = pd.concat([pd.read_parquet(f) for f in files])
df = df.sort_values('ts').reset_index(drop=True)
```

## Что делать если файл побился

Коллектор делает append через `pd.concat` + overwrite. При crash может
остаться последние ~500 rows не flushed. Данные валидны, просто неполны.
Не удалять файлы — коллектор продолжит append при рестарте.
