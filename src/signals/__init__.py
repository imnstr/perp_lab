# Импорты — ленивые. Используй конкретный модуль:
#   from src.signals.trend import TrendBias
# Это позволяет окружениям без numpy/pandas загружать сигналы,
# которые от них не зависят (liq_hunt, book_imb, funding, corr_break, combiner, base).

from .base import BaseSignal, SignalValue

__all__ = ["BaseSignal", "SignalValue"]
