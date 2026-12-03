from __future__ import annotations

import asyncio
import json
import time
from typing import AsyncIterator

import httpx
import websockets

from .base import ExchangeAdapter, OrderResult


class HyperliquidAdapter(ExchangeAdapter):
    """Тонкая обёртка над Hyperliquid REST + WS. Для live-режима подключить
    hyperliquid-python-sdk для подписи ордеров."""

    def __init__(self, endpoint: str, ws_endpoint: str,
                 private_key: str | None, wallet_address: str | None,
                 paper: bool = True):
        self.endpoint    = endpoint
        self.ws_endpoint = ws_endpoint
        self.private_key = private_key
        self.wallet      = wallet_address
        self.paper       = paper
        self._client     = httpx.AsyncClient(timeout=15)

    async def place_order(
        self, symbol: str, side: str, size: float,
        price: float | None = None, reduce_only: bool = False,
        post_only: bool = False,
    ) -> OrderResult:
        if self.paper:
            return OrderResult(
                order_id=f"paper-{int(time.time()*1000)}",
                symbol=symbol, side=side, size=size, price=price,
                status="filled_paper",
            )
        raise NotImplementedError("live mode требует hyperliquid-python-sdk, подключить в src/exchanges/hyperliquid.py")

    async def cancel_order(self, order_id: str, symbol: str) -> bool:
        if self.paper: return True
        raise NotImplementedError

    async def get_positions(self) -> list[dict]:
        if self.paper: return []
        r = await self._client.post(f"{self.endpoint}/info",
                                    json={"type": "clearinghouseState", "user": self.wallet})
        return r.json().get("assetPositions", [])

    async def get_funding_rate(self, symbol: str) -> float:
        r = await self._client.post(f"{self.endpoint}/info",
                                    json={"type": "metaAndAssetCtxs"})
        data = r.json()
        for ctx in data[1]:
            if ctx.get("name") == symbol:
                return float(ctx.get("funding", 0.0))
        return 0.0

    async def stream_trades(self, symbol: str) -> AsyncIterator[dict]:
        async for raw in self._subscribe({"type": "trades", "coin": symbol}):
            yield raw

    async def stream_book(self, symbol: str) -> AsyncIterator[dict]:
        async for raw in self._subscribe({"type": "l2Book", "coin": symbol}):
            yield raw

    async def stream_liquidations(self, symbol: str) -> AsyncIterator[dict]:
        # HL публикует fills через `userFills` для своего кошелька;
        # глобальный поток ликвидаций — через API deep-stream.
        # placeholder: пустой итератор до подключения конкретного стрима
        if False:
            yield {}
        return

    async def stream_ctx(self, symbol: str) -> AsyncIterator[dict]:
        """C3 (Fable): activeAssetCtx stream — mark/oracle/funding/openInterest."""
        async for raw in self._subscribe({"type": "activeAssetCtx", "coin": symbol}):
            yield raw

    async def stream_funding(self, symbol: str) -> AsyncIterator[dict]:
        while True:
            await asyncio.sleep(3600)
            yield {"symbol": symbol, "rate": await self.get_funding_rate(symbol)}

    async def _subscribe(self, subscription: dict):
        async for ws in websockets.connect(self.ws_endpoint):
            try:
                await ws.send(json.dumps({"method": "subscribe", "subscription": subscription}))
                async for msg in ws:
                    try:
                        yield json.loads(msg)
                    except Exception:
                        continue
            except Exception:
                await asyncio.sleep(2)
                continue
