from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class SignalValue:
    name:  str
    value: float            # [-1, +1]
    meta:  dict | None = None


class BaseSignal(ABC):
    name: str = "base"

    @abstractmethod
    async def compute(self, symbol: str, market_state) -> SignalValue:
        ...
