from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class BookLevel:
    price: float
    size:  float


class OrderBook:
    """L2 orderbook per symbol. Хранение как dict price→size, топ-N через sorted().
    Для реальных размеров книги (100-500 уровней) O(N log N) на запрос быстрее
    чем SortedDict при дешёвых апдейтах."""

    def __init__(self, symbol: str):
        self.symbol = symbol
        self._bids: dict[float, float] = {}
        self._asks: dict[float, float] = {}
        self.last_update_ts: float = 0.0

    def apply_snapshot(self, bids, asks, ts: float | None = None):
        self._bids = {float(p): float(s) for p, s in bids if float(s) > 0}
        self._asks = {float(p): float(s) for p, s in asks if float(s) > 0}
        self.last_update_ts = ts if ts is not None else time.time()

    def apply_update(self, side: str, price: float, size: float, ts: float | None = None):
        book = self._bids if side == "bid" else self._asks
        price = float(price)
        size  = float(size)
        if size == 0:
            book.pop(price, None)
        else:
            book[price] = size
        self.last_update_ts = ts if ts is not None else time.time()

    def best_bid(self) -> BookLevel | None:
        if not self._bids:
            return None
        p = max(self._bids)
        return BookLevel(p, self._bids[p])

    def best_ask(self) -> BookLevel | None:
        if not self._asks:
            return None
        p = min(self._asks)
        return BookLevel(p, self._asks[p])

    def mid(self) -> float | None:
        b, a = self.best_bid(), self.best_ask()
        if not b or not a:
            return None
        return (b.price + a.price) / 2

    def spread_bps(self) -> float | None:
        b, a = self.best_bid(), self.best_ask()
        if not b or not a or b.price == 0:
            return None
        return (a.price - b.price) / b.price * 10_000

    def top_bids(self, n: int = 20) -> list[BookLevel]:
        top = sorted(self._bids.keys(), reverse=True)[:n]
        return [BookLevel(p, self._bids[p]) for p in top]

    def top_asks(self, n: int = 20) -> list[BookLevel]:
        top = sorted(self._asks.keys())[:n]
        return [BookLevel(p, self._asks[p]) for p in top]

    def imbalance_top_n(self, n: int = 20) -> float | None:
        bids = self.top_bids(n)
        asks = self.top_asks(n)
        if not bids or not asks:
            return None
        bv = sum(l.size for l in bids)
        av = sum(l.size for l in asks)
        total = bv + av
        if total == 0:
            return None
        return (bv - av) / total

    def depth_top_n(self, n: int = 20) -> tuple[float, float]:
        return (
            sum(l.price * l.size for l in self.top_bids(n)),
            sum(l.price * l.size for l in self.top_asks(n)),
        )

    def is_ready(self) -> bool:
        return bool(self._bids and self._asks)


class _EmaTracker:
    def __init__(self, alpha: float):
        self.alpha = alpha
        self.value: float | None = None

    def update(self, x: float) -> float:
        if self.value is None:
            self.value = x
        else:
            self.value = self.alpha * x + (1 - self.alpha) * self.value
        return self.value


class OrderBookStore:
    def __init__(self, symbols: list[str], ema_period: int = 30, imb_depth: int = 20):
        self._books: dict[str, OrderBook]   = {s: OrderBook(s) for s in symbols}
        self._ema:   dict[str, _EmaTracker] = {
            s: _EmaTracker(alpha=2 / (ema_period + 1)) for s in symbols
        }
        self.imb_depth = imb_depth

    def book(self, symbol: str) -> OrderBook:
        return self._books[symbol]

    def apply_snapshot(self, symbol: str, bids, asks, ts: float | None = None):
        self._books[symbol].apply_snapshot(bids, asks, ts)
        self._recalc_ema(symbol)

    def apply_update(self, symbol: str, side: str, price: float, size: float, ts: float | None = None):
        self._books[symbol].apply_update(side, price, size, ts)
        self._recalc_ema(symbol)

    def _recalc_ema(self, symbol: str):
        imb = self._books[symbol].imbalance_top_n(self.imb_depth)
        if imb is None:
            return
        self._ema[symbol].update(imb)

    def imbalance_ema(self, symbol: str) -> float | None:
        return self._ema[symbol].value

    def mid(self, symbol: str) -> float | None:
        return self._books[symbol].mid()

    def depth(self, symbol: str, n: int = 20) -> tuple[float, float]:
        return self._books[symbol].depth_top_n(n)
