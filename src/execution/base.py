from __future__ import annotations

from ..exchanges.base import ExchangeAdapter


class BaseExecutor:
    def __init__(self, adapter: ExchangeAdapter, cfg):
        self.adapter = adapter
        self.cfg     = cfg

    def on_config_change(self, cfg):
        self.cfg = cfg

    async def run(self, request, report):
        raise NotImplementedError
