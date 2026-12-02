from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import AsyncIterator


@dataclass
class OrderResult:
    order_id: str
    symbol:   str
    side:     str
    size:     float
    price:    float | None
    status:   str
    fee_usd:  float = 0.0


class ExchangeAdapter(ABC):
    @abstractmethod
    async def place_order(
        self,
        symbol: str,
        side: str,
        size: float,
        price: float | None = None,
        reduce_only: bool = False,
        post_only: bool = False,
    ) -> OrderResult: ...

    @abstractmethod
    async def cancel_order(self, order_id: str, symbol: str) -> bool: ...

    @abstractmethod
    async def get_positions(self) -> list[dict]: ...

    @abstractmethod
    async def get_funding_rate(self, symbol: str) -> float: ...

    @abstractmethod
    def stream_trades(self, symbol: str) -> AsyncIterator[dict]: ...

    @abstractmethod
    def stream_book(self, symbol: str) -> AsyncIterator[dict]: ...

    @abstractmethod
    def stream_liquidations(self, symbol: str) -> AsyncIterator[dict]: ...

    @abstractmethod
    def stream_funding(self, symbol: str) -> AsyncIterator[dict]: ...
