"""Прямой probe подписки на activeAssetCtx. Показывает channel+data первых 3 сообщений."""
import asyncio, json, websockets

async def main():
    url = "wss://api.hyperliquid.xyz/ws"
    async with websockets.connect(url) as ws:
        for sub in [
            {"type": "activeAssetCtx",  "coin": "BTC"},
            {"type": "activeAssetData", "coin": "BTC"},
            {"type": "webData2",        "user": "0x0000000000000000000000000000000000000000"},
        ]:
            await ws.send(json.dumps({"method": "subscribe", "subscription": sub}))
            print(f"[SUB] {sub}")

        for _ in range(12):
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=10)
            except asyncio.TimeoutError:
                print("[TIMEOUT]"); break
            msg = json.loads(raw)
            ch = msg.get("channel")
            data = msg.get("data")
            print(f"[MSG] channel={ch}  keys={list(data.keys()) if isinstance(data, dict) else type(data).__name__}")
            if ch and ch in ("activeAssetCtx", "activeAssetData"):
                print(f"       data preview: {json.dumps(data)[:400]}")

asyncio.run(main())
