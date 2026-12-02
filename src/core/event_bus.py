from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Callable, Awaitable


@dataclass
class Event:
    type:  str
    data:  Any
    ts:    float = field(default_factory=lambda: __import__("time").time())


Handler = Callable[[Event], Awaitable[None]]


class EventBus:
    """Pub/sub шина поверх asyncio. Подписчики — coroutines."""

    def __init__(self):
        self._subs: dict[str, list[Handler]] = {}

    def subscribe(self, event_type: str, handler: Handler):
        self._subs.setdefault(event_type, []).append(handler)

    async def publish(self, event: Event):
        handlers = self._subs.get(event.type, [])
        if not handlers:
            return
        await asyncio.gather(
            *(self._safe_call(h, event) for h in handlers),
            return_exceptions=False,
        )

    async def _safe_call(self, handler: Handler, event: Event):
        try:
            await handler(event)
        except Exception as e:
            print(f"[BUS] handler for {event.type} raised: {e}")
