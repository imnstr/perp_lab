from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path

from ..config            import ConfigLoader
from ..core              import SharedState
from ..data.market_state import MarketState
from ..signals.regime     import RegimeFilter
from ..signals.trend      import TrendBias
from ..signals.cvd_div    import CvdDivergence
from ..signals.funding    import FundingBias
from ..signals.liq_hunt   import LiquidationHunt
from ..signals.book_imb   import BookImbalance
from ..signals.corr_break import CorrelationBreak
from ..signals.combiner   import Combiner
from ..risk              import Sizer, RiskGates
from ..execution.router  import ExecutionRouter

from .sim_executor import SimExecutor, SimConfig
from .replay       import load_history, merged_timeline, feed_candle
from .metrics      import compute as compute_metrics, EquityPoint, TradeRecord
from .report       import write_report


class BacktestPositionBook:
    """Простое хранилище открытых позиций: один actor на символ.
    Закрытие позиции → запись TradeRecord."""

    def __init__(self):
        self.positions: dict[str, dict] = {}
        self.history:   list[TradeRecord] = []

    def open(self, symbol, side, entry_price, size_contracts, notional, ts):
        self.positions[symbol] = {
            "side": side, "entry": entry_price, "size": size_contracts,
            "notional_entry": notional, "ts": ts,
        }

    def close(self, symbol, exit_price, ts) -> TradeRecord | None:
        pos = self.positions.pop(symbol, None)
        if not pos:
            return None
        direction = 1 if pos["side"] == "long" else -1
        pnl = (exit_price - pos["entry"]) * pos["size"] * direction
        rec = TradeRecord(
            symbol=symbol, side=pos["side"],
            entry_price=pos["entry"], exit_price=exit_price,
            size_contracts=pos["size"], notional_entry=pos["notional_entry"],
            realized_pnl=pnl, opened_ts=pos["ts"], closed_ts=ts,
            holding_s=ts - pos["ts"],
        )
        self.history.append(rec)
        return rec


class _StubAlerter:
    async def send(self, text: str): pass


async def run(
    from_date: str,
    to_date: str,
    config_path: str | Path = "config/default.yaml",
) -> Path:
    loader = ConfigLoader(Path(config_path), Path("config_history"))
    cfg    = loader.load()

    run_id = f"bt_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    print(f"[BT] run_id={run_id}  {from_date} → {to_date}  symbols={cfg.symbols}")

    ms = MarketState(symbols=cfg.symbols, candle_timeframes=["1m", "5m", "15m", "1h", "4h", "1d"])

    histories = {}
    for sym in cfg.symbols:
        hist = load_history(sym, "1m")
        if not hist:
            print(f"[BT] no history for {sym} — skip")
            continue
        histories[sym] = _filter_range(hist, from_date, to_date)
        print(f"[BT] {sym}: {len(histories[sym])} candles loaded")
    if not histories:
        raise RuntimeError("no history loaded, run scripts/fetch_history.py first")

    signals = [
        RegimeFilter(cfg.regime.adx_trend_min, cfg.regime.adx_range_max,
                     cfg.regime.hurst_trend_min, cfg.regime.hurst_range_max,
                     cfg.regime.adx_period, cfg.regime.hurst_window),
        TrendBias(), CvdDivergence(), FundingBias(),
        LiquidationHunt(), BookImbalance(), CorrelationBreak(leader=cfg.symbols[0]),
    ]
    combiner = Combiner(signals, cfg.signals.weights, cfg.signals.enabled, cfg.signals.threshold_entry)
    sizer    = Sizer(cfg.risk.base_size_pct, cfg.risk.kelly_fraction)
    gates    = RiskGates(cfg)

    state = SharedState(starting_equity_usd=cfg.capital.starting_equity_usd)
    sim   = SimExecutor(ms, SimConfig())
    router = ExecutionRouter(sim, cfg)
    book   = BacktestPositionBook()

    equity_curve: list[EquityPoint] = []

    bar_count = 0
    evaluate_every = 5   # вызов strategy раз в 5 1m-свечей = каждые 5 минут симуляции
    for ev in merged_timeline(histories):
        feed_candle(ms, ev.symbol, ev.candle)
        bar_count += 1

        # regime раз в час (60 баров 1m)
        if bar_count % 60 == 0:
            for sym in histories:
                rv = await signals[0].compute(sym, ms)
                ms.set_regime(sym, rv.meta.get("regime", "chop"))
                ms.record_hourly_volatility(sym)

        # основной цикл — каждые N баров: сигнал + вход/выход
        if bar_count % evaluate_every != 0:
            continue

        for sym in histories:
            price = ms.last_price(sym)
            if price is None:
                continue

            # exit-логика: единые правила из strategy.exit_rules
            if sym in book.positions:
                pos = book.positions[sym]
                atr = ms.atr(sym, period=cfg.stops.atr_period, timeframe=cfg.stops.atr_timeframe)
                from ..strategy.exit_rules import evaluate_exit
                decision = evaluate_exit(
                    side=pos["side"], entry_price=pos["entry"],
                    current_price=price, opened_ts=pos["ts"], now_ts=ev.ts,
                    atr=atr, atr_mult_stop=cfg.stops.atr_mult_stop,
                    atr_mult_take=cfg.stops.atr_mult_take,
                    time_stop_hours=cfg.stops.time_stop_hours,
                )
                if decision.should_exit:
                    rec = book.close(sym, price, ev.ts)
                    if rec:
                        state.realized_pnl_usd += rec.realized_pnl
                        if sym in state.positions:
                            state.positions.pop(sym, None)
                continue

            # entry
            result = await combiner.compute(sym, ms)
            if abs(result.conviction) < combiner.threshold_entry:
                continue

            dd_gate = gates.check_drawdown(state)
            if not dd_gate.allowed:
                continue

            cur_vol = ms.realized_volatility(sym)
            med_vol = ms.median_volatility(sym)
            vol_gate = gates.check_volatility(cur_vol, med_vol)
            if not vol_gate.allowed:
                continue

            corr_penalty = gates.check_correlation(state, sym, ms.correlation_lookup)
            sized = sizer.size(
                state.current_equity_usd(), result.conviction,
                vol_adjustment=vol_gate.size_multiplier,
                correlation_penalty=corr_penalty,
            )
            if sized.notional_usd < cfg.risk.min_notional_usd:
                continue
            cap_gate = gates.check_position_cap(state, sized.notional_usd)
            if not cap_gate.allowed:
                continue

            side = "long" if result.conviction > 0 else "short"
            # прямой fill через sim для точности (router сам крутит post_only/fallback)
            order = await sim.place_order(sym, "buy" if side == "long" else "sell",
                                          sized.notional_usd / price)
            if order.status != "filled":
                continue
            book.open(sym, side, order.price, sized.notional_usd / price,
                      sized.notional_usd, ev.ts)
            from ..core.state import Position
            state.positions[sym] = Position(
                symbol=sym, side=side, entry_price=order.price,
                size_contracts=sized.notional_usd / order.price,
                notional_usd=sized.notional_usd * (1 if side == "long" else -1),
                opened_ts=ev.ts,
            )

        # equity snapshot раз в час симуляции
        if bar_count % 60 == 0:
            # mark-to-market по текущему прайсу
            unrealized = 0.0
            for sym, pos in book.positions.items():
                p = ms.last_price(sym)
                if p is None: continue
                direction = 1 if pos["side"] == "long" else -1
                unrealized += (p - pos["entry"]) * pos["size"] * direction
            equity = state.starting_equity_usd + state.realized_pnl_usd + unrealized
            equity_curve.append(EquityPoint(ts=ev.ts, equity=equity))

    # закрываем всё что открыто в конце периода
    if histories and equity_curve:
        last_ts = equity_curve[-1].ts
        for sym in list(book.positions.keys()):
            p = ms.last_price(sym)
            if p:
                rec = book.close(sym, p, last_ts)
                if rec:
                    state.realized_pnl_usd += rec.realized_pnl

    equity_curve.append(EquityPoint(
        ts=equity_curve[-1].ts + 1 if equity_curve else time.time(),
        equity=state.starting_equity_usd + state.realized_pnl_usd,
    ))

    metrics = compute_metrics(equity_curve, book.history, state.starting_equity_usd)
    report_path = write_report(run_id, metrics, equity_curve, book.history)
    print(f"[BT] done. trades={metrics.num_trades}  return={metrics.total_return_pct:+.2f}%  "
          f"sharpe={metrics.sharpe:.2f}  maxDD={metrics.max_drawdown_pct:.2f}%")
    print(f"[BT] report → {report_path}")
    return report_path


def _filter_range(candles, from_date: str, to_date: str):
    import datetime as dt
    start = int(dt.datetime.fromisoformat(from_date).timestamp())
    end   = int(dt.datetime.fromisoformat(to_date).timestamp())
    return [c for c in candles if start <= c.ts <= end]
