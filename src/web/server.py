from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles


BASE = Path(__file__).parent


def create_app(context) -> FastAPI:
    """context — dict с ключами: state, db, config_loader, combiner, gates, kill_cb."""
    app = FastAPI(title="perp_lab")

    app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")

    state         = context["state"]
    db            = context["db"]
    config_loader = context["config_loader"]
    kill_cb       = context["kill_cb"]

    @app.get("/", response_class=HTMLResponse)
    async def index():
        """Dashboard — статический HTML, значения подтягиваются через /api/stats"""
        html = (BASE / "static" / "index.html").read_text()
        return HTMLResponse(html)

    @app.get("/api/stats")
    async def stats():
        snap = state.snapshot()
        return {
            "equity":    snap.equity_usd,
            "realized":  snap.realized_usd,
            "unrealized": snap.unrealized_usd,
            "dd_pct":    state.drawdown_pct(),
            "positions": [
                {"symbol": p.symbol, "side": p.side,
                 "notional_usd": p.notional_usd, "entry_price": p.entry_price,
                 "peak_pnl_usd": p.peak_pnl_usd}
                for p in state.positions.values()
            ],
            "trading_enabled": state.trading_enabled,
            "pause_reason":    state.pause_reason,
        }

    @app.get("/api/equity_curve")
    async def equity_curve():
        return await db.equity_curve(limit=500)

    @app.get("/api/signals/{symbol}")
    async def signals_for(symbol: str):
        # context["combiner"] + market_state — здесь должен прийти последний snapshot
        latest = context.get("latest_signals", {}).get(symbol, {})
        return latest

    @app.get("/api/config")
    async def get_config():
        return config_loader.current.model_dump()

    @app.post("/api/config/update")
    async def update_config(patch: dict[str, Any]):
        try:
            new_cfg = await config_loader.apply_patch(patch)
            await db.log_config_patch(patch, applied_by="web")
            return {"ok": True, "config": new_cfg.model_dump()}
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/strategy/toggle/{name}")
    async def toggle_strategy(name: str, enabled: bool):
        patch = {"signals": {"enabled": {name: enabled}}}
        return await update_config(patch)

    @app.post("/api/kill-switch")
    async def kill_switch(pin: str | None = None):
        await kill_cb(reason="web_kill_switch", pin=pin)
        return {"ok": True}

    @app.get("/api/liqmap")
    async def liqmap():
        """Position-ledger health, per-symbol liquidation map row, shadow events."""
        fn = context.get("liqmap_status")
        if fn is None:
            return {"enabled": False}
        return await fn()

    @app.get("/api/trend")
    async def trend():
        """Trend paper book: equity, weights vs targets, trades, equity curve."""
        fn = context.get("trend_status")
        if fn is None:
            return {"enabled": False}
        return await fn()

    @app.get("/api/trades")
    async def trades(limit: int = 50):
        return await db.recent_trades(limit=limit)

    return app
