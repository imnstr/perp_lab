from __future__ import annotations

import argparse
import asyncio
import json
import logging
import logging.handlers
import os
import time
from pathlib import Path

import uvicorn


def setup_logging(level: str = "INFO"):
    """Rotating-file + stdout логирование. Вызывается один раз при старте."""
    logs_dir = Path("logs")
    logs_dir.mkdir(exist_ok=True)
    handler_file = logging.handlers.RotatingFileHandler(
        logs_dir / "trader.log", maxBytes=10_000_000, backupCount=5, encoding="utf-8",
    )
    handler_file.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-5s %(name)s | %(message)s"
    ))
    handler_stdout = logging.StreamHandler()
    handler_stdout.setFormatter(logging.Formatter("%(message)s"))

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    # предотвращаем дубли при перезапуске
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(handler_file)
    root.addHandler(handler_stdout)

    # Приглушаем болтливых
    for noisy in ("uvicorn.access", "uvicorn.error", "httpx", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


log = logging.getLogger("perp_lab")

from .config            import ConfigLoader
from .core              import EventBus, SharedState
from .core.scheduler    import Scheduler
from .exchanges.hyperliquid import HyperliquidAdapter
from .data.market_state import MarketState
from .data.liquidations import Liquidation
from .storage           import Database
from .signals.regime     import RegimeFilter
from .signals.trend      import TrendBias
from .signals.cvd_div    import CvdDivergence
from .signals.funding    import FundingBias
from .signals.liq_hunt   import LiquidationHunt
from .signals.book_imb   import BookImbalance
from .signals.corr_break import CorrelationBreak
from .signals.pair_zscore import PairZScore
from .signals.oi_change   import OiChange
from .signals.combiner   import Combiner
from .risk              import Sizer, RiskGates
from .execution.router  import ExecutionRouter
from .strategy          import CompositeStrategy
from .alerts            import TelegramAlerter
from .web               import create_app


def build(mode: str, config_path: str = "config/default.yaml"):
    loader = ConfigLoader(Path(config_path), Path("config_history"))
    cfg    = loader.load()
    state  = SharedState(starting_equity_usd=cfg.capital.starting_equity_usd)
    db     = Database(cfg.storage.db_path, wal=cfg.storage.wal_mode)

    market_state = MarketState(
        symbols=cfg.symbols,
        candle_timeframes=["1m", "5m", "15m", "1h", "4h", "1d"],
    )

    signals = [
        RegimeFilter(cfg.regime.adx_trend_min, cfg.regime.adx_range_max,
                     cfg.regime.hurst_trend_min, cfg.regime.hurst_range_max,
                     cfg.regime.adx_period, cfg.regime.hurst_window),
        TrendBias(),
        CvdDivergence(),
        FundingBias(),
        LiquidationHunt(),
        BookImbalance(),
        CorrelationBreak(leader=cfg.symbols[0] if cfg.symbols else "BTC"),
        PairZScore(leader=cfg.symbols[0] if cfg.symbols else "BTC"),
        OiChange(),   # C1 (Fable): IC=-0.219 only signal survived multi-testing
    ]
    combiner = Combiner(signals, cfg.signals.weights, cfg.signals.enabled, cfg.signals.threshold_entry)
    sizer    = Sizer(cfg.risk.base_size_pct, cfg.risk.kelly_fraction)
    gates    = RiskGates(cfg)

    loader.subscribe(combiner.on_config_change)
    loader.subscribe(sizer.on_config_change)
    loader.subscribe(gates.on_config_change)

    live_adapter = HyperliquidAdapter(
        endpoint=cfg.exchange.endpoint,
        ws_endpoint=cfg.exchange.ws_endpoint,
        private_key=None, wallet_address=None,
        paper=(mode != "live"),
    )
    # В paper и backtest подменяем executor на SimExecutor:
    # он использует живой WS через `data_source` и симулирует fill'ы по
    # last_price + slippage модели (цена ордера корректная, PnL считается).
    if mode in ("paper", "backtest"):
        from .backtest.sim_executor import SimExecutor, SimConfig
        adapter = SimExecutor(market_state, SimConfig(),
                              data_source=live_adapter if mode == "paper" else None)
    else:
        adapter = live_adapter

    router = ExecutionRouter(adapter, cfg)
    loader.subscribe(router.on_config_change)

    alerter  = TelegramAlerter()
    strategy = CompositeStrategy(state, combiner, sizer, gates, router, db, alerter)

    return loader, state, db, market_state, adapter, router, strategy, alerter, cfg


async def kill_switch(state, adapter, db, alerter, reason: str):
    state.kill(reason)
    for sym, pos in list(state.positions.items()):
        try:
            await adapter.place_order(
                sym, "sell" if pos.side == "long" else "buy",
                pos.size_contracts, reduce_only=True,
            )
        except Exception as e:
            print(f"[KILL] close {sym} failed: {e}")
    await alerter.send(f"⛔⛔ KILL SWITCH ⛔⛔  reason: {reason}")


# ─────────────────────────── ws ingestion ───────────────────────────

async def _trades_pump(adapter, market_state: MarketState, symbol: str):
    try:
        async for msg in adapter.stream_trades(symbol):
            for t in _extract_trades(msg):
                market_state.ingest_trade(
                    symbol, t["ts"], t["price"], t["size"], t["side"],
                    tid=t.get("tid"),
                )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"[WS] trades {symbol} crashed: {e}")


async def _book_pump(adapter, market_state: MarketState, symbol: str):
    """Hyperliquid `l2Book` канал всегда шлёт полный top-N snapshot на каждое
    обновление (НЕ инкрементальные diff'ы). Поэтому apply_snapshot покрывает
    весь feed — apply_update пока не нужен. Если HL сменит формат, парсер в
    `_extract_book` надо будет расширить под {side, price, size} события."""
    try:
        async for msg in adapter.stream_book(symbol):
            snap = _extract_book(msg)
            if snap:
                market_state.ingest_book_snapshot(
                    symbol, snap["bids"], snap["asks"], snap.get("ts"),
                )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.warning(f"[WS] book {symbol} crashed: {e}")


async def _funding_pump(adapter, market_state: MarketState, symbol: str):
    try:
        async for msg in adapter.stream_funding(symbol):
            if "rate" in msg:
                market_state.ingest_funding(symbol, msg["rate"])
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"[WS] funding {symbol} crashed: {e}")


async def _ctx_pump(adapter, market_state: MarketState, symbol: str):
    """C3 (Fable): activeAssetCtx → ctx_store для OI/funding/premium сигналов."""
    if not hasattr(adapter, "stream_ctx"):
        log.warning(f"[ctx_pump] {symbol}: adapter missing stream_ctx — skip")
        return
    log.info(f"[ctx_pump] {symbol}: subscribing activeAssetCtx")
    n_recv = 0
    n_ingest = 0
    try:
        async for msg in adapter.stream_ctx(symbol):
            n_recv += 1
            if n_recv <= 3:
                log.info(f"[ctx_pump] {symbol}: msg #{n_recv} channel={msg.get('channel') if isinstance(msg, dict) else type(msg).__name__}")
            if not isinstance(msg, dict) or msg.get("channel") != "activeAssetCtx":
                continue
            data = msg.get("data")
            if not isinstance(data, dict):
                continue
            ctx = data.get("ctx") or data
            try:
                mark = float(ctx.get("markPx", 0)) if ctx.get("markPx") else None
                oracle = float(ctx.get("oraclePx", 0)) if ctx.get("oraclePx") else None
                funding = float(ctx.get("funding", 0)) if ctx.get("funding") else 0.0
                oi = float(ctx.get("openInterest", 0)) if ctx.get("openInterest") else 0.0
                premium = ((mark - oracle) / oracle) if (mark and oracle) else None
                market_state.ingest_ctx(symbol,
                                         mark_px=mark, oracle_px=oracle,
                                         funding=funding, open_interest=oi,
                                         premium=premium)
                n_ingest += 1
                if n_ingest in (1, 10, 100) or n_ingest % 500 == 0:
                    log.info(f"[ctx_pump] {symbol}: ingested {n_ingest} ctx events (last oi={oi})")
            except (KeyError, ValueError, TypeError) as pe:
                log.warning(f"[ctx_pump] {symbol}: parse error {pe} on ctx={ctx}")
                continue
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.warning(f"[ctx_pump] {symbol} crashed: {e}")


async def _liquidations_pump(adapter, market_state: MarketState, symbol: str):
    try:
        async for msg in adapter.stream_liquidations(symbol):
            if not msg:
                continue
            liq = Liquidation.from_raw(
                symbol=symbol, ts=msg.get("ts", time.time()),
                side=msg["side"], size=msg["size"], price=msg["price"],
            )
            market_state.ingest_liquidation(liq)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"[WS] liquidations {symbol} crashed: {e}")


def _extract_trades(msg) -> list[dict]:
    """Нормализация Hyperliquid trades-feed. Формат:
    {"channel":"trades","data":[{"coin":"BTC","side":"B","px":"50000","sz":"0.1","time":169...}]}
    side B=buy aggressor, A=sell aggressor."""
    if not isinstance(msg, dict):
        return []
    if msg.get("channel") != "trades":
        return []
    data = msg.get("data")
    if not isinstance(data, list):
        return []
    out = []
    for t in data:
        if not isinstance(t, dict):
            continue
        try:
            side = "buy" if t.get("side") == "B" else "sell"
            out.append({
                "ts":    (t.get("time") or int(time.time() * 1000)) / 1000,
                "price": float(t["px"]),
                "size":  float(t["sz"]),
                "side":  side,
                "tid":   t.get("tid"),  # A3: для dedup в market_state
            })
        except (KeyError, ValueError, TypeError):
            continue
    return out


def _extract_book(msg):
    """Hyperliquid l2Book: {"channel":"l2Book","data":{"coin":"BTC","levels":[[bid rows],[ask rows]], "time":...}}
    Row: {"px":"50000","sz":"1.5","n":3}"""
    if not isinstance(msg, dict):
        return None
    if msg.get("channel") != "l2Book":
        return None
    data = msg.get("data")
    if not isinstance(data, dict):
        return None
    levels = data.get("levels")
    if not isinstance(levels, list) or len(levels) != 2:
        return None
    bids = [(float(r["px"]), float(r["sz"])) for r in levels[0]]
    asks = [(float(r["px"]), float(r["sz"])) for r in levels[1]]
    return {"bids": bids, "asks": asks, "ts": (data.get("time") or 0) / 1000}


# ─────────────────────────── scheduler tasks ────────────────────────

def register_scheduler_tasks(
    sched: Scheduler, state: SharedState, market_state: MarketState,
    strategy: CompositeStrategy, db: Database, cfg,
    regime_signal: RegimeFilter, latest_signals: dict,
    adapter, mode: str, alerter,
):
    symbols = cfg.symbols

    async def evaluate_all():
        for sym in symbols:
            try:
                await strategy.evaluate_symbol(sym, market_state)
            except Exception as e:
                print(f"[STRAT] {sym} evaluate failed: {e}")
            # cache последнего breakdown для веб-UI
            try:
                result = await strategy.combiner.compute(sym, market_state)
                latest_signals[sym] = {
                    "conviction": result.conviction,
                    "breakdown":  result.breakdown,
                    "meta":       result.meta,
                }
            except Exception:
                pass

    async def snapshot_state():
        snap = state.snapshot()
        await db.snapshot(
            equity=snap.equity_usd, realized=snap.realized_usd,
            unrealized=snap.unrealized_usd,
            open_pos=snap.open_positions,
            dd_pct=state.drawdown_pct(),
        )

    async def maintain_regime():
        for sym in symbols:
            try:
                rv = await regime_signal.compute(sym, market_state)
                market_state.set_regime(sym, rv.meta.get("regime", "chop"))
            except Exception as e:
                print(f"[REGIME] {sym} failed: {e}")
            market_state.record_hourly_volatility(sym)

    async def cascade_scan():
        for sym in symbols:
            market_state.detect_liq_cascade(sym)

    async def check_positions():
        """B1 (Fable): отдельный tick 5s только для управления открытыми позициями.
        Fable замерил +15.5 bps/trade при переходе с 30s на 5s polling."""
        for sym in list(state.positions.keys()):
            try:
                await strategy._manage_open_position(sym, market_state)
            except Exception as e:
                print(f"[POS_CHECK] {sym} failed: {e}")

    async def reconcile_positions():
        # Только для live — SimExecutor всегда отдаёт [], так что сверка бессмысленна.
        if mode != "live":
            return
        try:
            remote = await adapter.get_positions()
        except Exception as e:
            print(f"[RECONCILE] get_positions failed: {e}")
            return
        remote_by_sym = {p.get("coin") or p.get("symbol"): p for p in remote if p}
        local_syms  = set(state.positions.keys())
        remote_syms = set(remote_by_sym.keys())

        missing_on_exchange = local_syms - remote_syms
        extra_on_exchange   = remote_syms - local_syms
        mismatches: list[str] = []

        for sym in local_syms & remote_syms:
            local = state.positions[sym]
            rem   = remote_by_sym[sym]
            rem_sz = float(rem.get("size", rem.get("szi", 0)) or 0)
            if abs(abs(local.size_contracts) - abs(rem_sz)) / max(abs(local.size_contracts), 1e-9) > 0.1:
                mismatches.append(f"{sym}: local={local.size_contracts:.4f} remote={rem_sz:.4f}")

        if missing_on_exchange or extra_on_exchange or mismatches:
            reason = f"reconcile_drift missing={list(missing_on_exchange)} " \
                     f"extra={list(extra_on_exchange)} mismatch={mismatches}"
            state.kill(reason)
            await alerter.send(f"⛔ reconcile drift — trading paused: {reason}")

    sched.add("evaluate_all",   30.0,  evaluate_all)         # entry eval
    sched.add("check_positions", 5.0,  check_positions)      # B1: exit eval @ 5s
    sched.add("snapshot_state", float(cfg.storage.snapshot_interval_s), snapshot_state)
    sched.add("maintain_regime",300.0, maintain_regime)
    sched.add("cascade_scan",   60.0,  cascade_scan)
    sched.add("reconcile_positions", 300.0, reconcile_positions)


# ─────────────────────────── entrypoints ────────────────────────────

async def run_live(args):
    setup_logging(level=os.getenv("LOG_LEVEL", "INFO"))
    (loader, state, db, market_state, adapter, router,
     strategy, alerter, cfg) = build(args.mode, config_path=args.config)
    await db.connect()

    # Восстановление позиций из БД (если был рестарт)
    saved_positions = await db.load_positions()
    if saved_positions:
        from .core.state import Position
        for row in saved_positions:
            state.positions[row["symbol"]] = Position(
                symbol=row["symbol"], side=row["side"],
                entry_price=row["entry_price"],
                size_contracts=row["size_contracts"],
                notional_usd=row["notional_usd"],
                opened_ts=row["opened_ts"],
                stop_price=row.get("stop_price"),
                take_price=row.get("take_price"),
                open_fees_usd=row.get("open_fees_usd", 0.0),
                peak_price=row.get("peak_price"),
            )
        log.info(f"[BOOT] restored {len(saved_positions)} positions from DB")

    # Прогрев: тянем 14 дней свечей и funding history через REST.
    # Без этого regime/trend/CVD ничего не считают пока не накопится live-история.
    log.info(f"[WARMUP] starting history prefetch for {cfg.symbols}")
    from .data.warmup import warmup_all, fetch_initial_funding, warmup_cvd_from_candles
    await warmup_all(market_state, cfg.symbols, lookback_days=14)
    await fetch_initial_funding(market_state, cfg.symbols)
    warmup_cvd_from_candles(market_state, cfg.symbols)
    log.info("[WARMUP] done, moving to live loop")

    latest_signals: dict[str, dict] = {}

    async def kill_cb(reason: str, pin: str | None = None):
        await kill_switch(state, adapter, db, alerter, reason)

    app = create_app({
        "state":         state,
        "db":            db,
        "config_loader": loader,
        "combiner":      strategy.combiner,
        "gates":         strategy.gates,
        "kill_cb":       kill_cb,
        "latest_signals": latest_signals,
    })

    # ws feeds per symbol
    feed_tasks: list[asyncio.Task] = []
    for sym in cfg.symbols:
        feed_tasks += [
            asyncio.create_task(_trades_pump(adapter, market_state, sym)),
            asyncio.create_task(_book_pump(adapter, market_state, sym)),
            asyncio.create_task(_funding_pump(adapter, market_state, sym)),
            asyncio.create_task(_ctx_pump(adapter, market_state, sym)),
            asyncio.create_task(_liquidations_pump(adapter, market_state, sym)),
        ]

    # scheduler
    sched = Scheduler()
    # отдельный regime signal для `maintain_regime` (чтобы не крутить все сигналы в этом тике)
    regime_signal = strategy.combiner.signals[0]  # первый в списке — RegimeFilter
    register_scheduler_tasks(
        sched, state, market_state, strategy, db, cfg, regime_signal, latest_signals,
        adapter=adapter, mode=args.mode, alerter=alerter,
    )
    await sched.start()

    # web server
    server = uvicorn.Server(uvicorn.Config(
        app, host=cfg.web.host, port=cfg.web.port, log_level="info",
    ))
    web_task = asyncio.create_task(server.serve())

    log.info(f"[BOOT] perp_lab mode={args.mode}  symbols={cfg.symbols}  "
             f"web=http://{cfg.web.host}:{cfg.web.port}")
    await alerter.send(f"🚀 perp_lab started · mode={args.mode} · symbols={cfg.symbols}")

    try:
        await web_task
    except (KeyboardInterrupt, asyncio.CancelledError):
        log.info("[STOP] shutdown signal")
    finally:
        await sched.stop()
        for t in feed_tasks:
            t.cancel()
        for t in feed_tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        await db.close()


async def run_backtest(args):
    from .backtest.engine import run as bt_run
    await bt_run(from_date=args.from_date, to_date=args.to_date)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=["paper", "live", "backtest"], default="paper")
    p.add_argument("--config", default="config/default.yaml",
                   help="путь к YAML-конфигу (default или scalp)")
    p.add_argument("--from", dest="from_date")
    p.add_argument("--to",   dest="to_date")
    args = p.parse_args()
    if args.mode == "backtest":
        asyncio.run(run_backtest(args))
    else:
        asyncio.run(run_live(args))


if __name__ == "__main__":
    main()
