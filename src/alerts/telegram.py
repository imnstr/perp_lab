from __future__ import annotations

import os
import httpx


class TelegramAlerter:
    def __init__(self, token: str | None = None, chat_id: int | None = None):
        self.token   = token   or os.getenv("TELEGRAM_BOT_TOKEN")
        self.chat_id = chat_id or int(os.getenv("TELEGRAM_CHAT_ID", "0") or 0)

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    async def send(self, text: str):
        if not self.enabled:
            return
        async with httpx.AsyncClient(timeout=10) as hx:
            try:
                await hx.post(
                    f"https://api.telegram.org/bot{self.token}/sendMessage",
                    json={"chat_id": self.chat_id, "text": text, "parse_mode": "Markdown"},
                )
            except Exception as e:
                print(f"[TG] send failed: {e}")
