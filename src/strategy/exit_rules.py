"""Exit-правила: stop/take/time-stop + trailing stop + partial take.
Используется live (composite) и backtest (engine) из одного места."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ExitDecision:
    should_exit:        bool
    reason:             str | None
    change_pct:         float
    stop_pct:           float
    take_pct:           float
    new_peak_price:     float | None = None   # для обновления trailing stop
    partial_take_size:  float = 0.0           # 0..1 — доля для частичного закрытия


def compute_stop_take_pct(entry_price: float, atr: float,
                          atr_mult_stop: float, atr_mult_take: float) -> tuple[float, float]:
    if atr > 0 and entry_price > 0:
        return atr * atr_mult_stop / entry_price, atr * atr_mult_take / entry_price
    return 0.02, 0.03


def evaluate_exit(
    side: str, entry_price: float, current_price: float,
    opened_ts: float, now_ts: float, atr: float,
    atr_mult_stop: float, atr_mult_take: float,
    time_stop_hours: float,
    peak_price: float | None = None,
    trailing_trigger_atr: float = 0.0,     # через сколько ATR от входа активируется trail
    trailing_distance_atr: float = 0.0,    # на сколько ATR ниже пика держать trail-stop
    partial_take_atr: float = 0.0,         # на какой дистанции сделать частичный take
    partial_take_fraction: float = 0.0,    # сколько % закрыть на partial_take
) -> ExitDecision:
    direction = 1 if side == "long" else -1
    change_pct = (current_price - entry_price) / entry_price * direction

    stop_pct, take_pct = compute_stop_take_pct(entry_price, atr, atr_mult_stop, atr_mult_take)
    holding_s = now_ts - opened_ts

    # Обновляем peak (favorable direction от entry)
    new_peak = peak_price if peak_price is not None else entry_price
    if direction == 1 and current_price > new_peak:
        new_peak = current_price
    elif direction == -1 and current_price < new_peak:
        new_peak = current_price

    # Партиал-тейк: если достигли partial_take_atr И partial_take_fraction > 0
    # и ещё не брали partial — тут возвращаем partial_take_size, НЕ закрываем позицию целиком
    # Caller должен запомнить что partial уже был (через state Position.partial_taken bool).
    # Для первой версии просто возвращаем флаг — caller разберётся.
    partial_pct_target = (atr * partial_take_atr / entry_price) if (atr > 0 and partial_take_atr > 0) else 0
    partial_hit = (partial_pct_target > 0
                   and change_pct >= partial_pct_target
                   and partial_take_fraction > 0)

    # Trailing stop: активируется когда change_pct >= trailing_trigger_atr × ATR_pct
    trail_trigger_pct = (atr * trailing_trigger_atr / entry_price) if (atr > 0 and trailing_trigger_atr > 0) else 0
    trail_dist_pct    = (atr * trailing_distance_atr / entry_price) if (atr > 0 and trailing_distance_atr > 0) else 0

    peak_change_pct = (new_peak - entry_price) / entry_price * direction

    # Основные exit-условия
    if change_pct <= -stop_pct:
        return ExitDecision(True, f"stop {change_pct*100:+.2f}%",
                            change_pct, stop_pct, take_pct, new_peak)

    # Trailing stop — приоритет если активирован (peak достиг trigger)
    trail_active = trail_trigger_pct > 0 and peak_change_pct >= trail_trigger_pct
    if trail_active:
        drawdown_from_peak = (new_peak - current_price) / entry_price * direction
        if drawdown_from_peak >= trail_dist_pct:
            return ExitDecision(True,
                                f"trail {change_pct*100:+.2f}% (peak {peak_change_pct*100:+.2f}%)",
                                change_pct, stop_pct, take_pct, new_peak)

    # A8 (Fable): fixed take работает ВСЕГДА пока trailing не активирован.
    # Старая реализация: trail_trigger>0 полностью отключал take — теперь
    # take ловит gap-moves которые проскочили trigger.
    if not trail_active and change_pct >= take_pct:
        return ExitDecision(True, f"take {change_pct*100:+.2f}%",
                            change_pct, stop_pct, take_pct, new_peak)

    if holding_s >= time_stop_hours * 3600:
        return ExitDecision(True, f"time_stop {int(holding_s/60)}m",
                            change_pct, stop_pct, take_pct, new_peak)

    # Partial take fire
    if partial_hit:
        return ExitDecision(False, "partial_take_signal",
                            change_pct, stop_pct, take_pct, new_peak,
                            partial_take_size=partial_take_fraction)

    return ExitDecision(False, None, change_pct, stop_pct, take_pct, new_peak)
