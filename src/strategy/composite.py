from __future__ import annotations

import time

from ..core           import SharedState
from ..signals.combiner import Combiner
from ..risk            import Sizer, RiskGates
from ..execution.router import ExecutionRouter, OrderRequest
from ..storage         import Database


class CompositeStrategy:
    """Единственный модуль, который видит все слои сразу."""

    def __init__(
        self,
        state:    SharedState,
        combiner: Combiner,
        sizer:    Sizer,
        gates:    RiskGates,
        router:   ExecutionRouter,
        db:       Database,
        alerter,
    ):
        self.state    = state
        self.combiner = combiner
        self.sizer    = sizer
        self.gates    = gates
        self.router   = router
        self.db       = db
        self.alerter  = alerter

    async def evaluate_symbol(self, symbol: str, market_state) -> None:
        if not self.state.trading_enabled:
            return
        if time.time() < self.state.pause_until_ts:
            return

        dd = self.gates.check_drawdown(self.state)
        if not dd.allowed:
            self.state.pause_until_ts = time.time() + 3600
            self.state.pause_reason   = dd.reason
            await self.alerter.send(f"⛔ drawdown gate: {dd.reason}")
            return

        # сначала exit-логика по открытой позиции
        if symbol in self.state.positions:
            await self._manage_open_position(symbol, market_state)
            if symbol in self.state.positions:
                return  # позиция ещё жива — не открываем вторую
            # иначе — позиция закрыта, дальше можем смотреть вход заново

        result = await self.combiner.compute(symbol, market_state)
        for name, value in result.breakdown.items():
            await self.db.log_signal(symbol, name, value, result.meta.get(name))

        if abs(result.conviction) < self.combiner.threshold_entry:
            return

        # A2 (Fable): log каждый отклонённый сигнал — Fable насчитал 2362 из
        # 2431 non-opens были из-за уже открытой позиции + size cut. Теперь видно в логах.
        import logging
        log = logging.getLogger("perp_lab.strategy")

        if symbol in self.state.positions:
            log.info(f"[SKIP:open_pos] {symbol} conv={result.conviction:+.3f} already has position")
            return

        cur_vol = market_state.realized_volatility(symbol)
        med_vol = market_state.median_volatility(symbol)
        vol_gate = self.gates.check_volatility(cur_vol, med_vol)
        if not vol_gate.allowed:
            log.info(f"[SKIP:vol] {symbol} conv={result.conviction:+.3f} reason={vol_gate.reason}")
            return

        corr_penalty = self.gates.check_correlation(
            self.state, symbol, market_state.correlation_lookup
        )

        sized = self.sizer.size(
            self.state.current_equity_usd(),
            result.conviction,
            vol_adjustment=vol_gate.size_multiplier,
            correlation_penalty=corr_penalty,
        )
        min_not = self.gates.cfg.risk.min_notional_usd
        if sized.notional_usd < min_not:
            log.info(
                f"[SKIP:size] {symbol} conv={result.conviction:+.3f} "
                f"notional=${sized.notional_usd:.2f} < min=${min_not} "
                f"(corr_penalty={corr_penalty:.2f} vol_adj={vol_gate.size_multiplier:.2f})"
            )
            return

        cap_gate = self.gates.check_position_cap(self.state, sized.notional_usd)
        if not cap_gate.allowed:
            log.info(f"[SKIP:cap] {symbol} conv={result.conviction:+.3f} "
                     f"notional=${sized.notional_usd:.2f} reason={cap_gate.reason}")
            return

        side = "long" if result.conviction > 0 else "short"
        price = market_state.last_price(symbol)
        if price is None or price <= 0:
            return

        req = OrderRequest(
            symbol=symbol, side=side,
            notional_usd=sized.notional_usd,
            reference_price=price,
            urgency="normal",
            client_tag=f"open:{symbol}",
        )
        report = await self.router.execute(req)
        if report.filled_usd < sized.notional_usd * 0.5:
            await self.alerter.send(
                f"⚠️ partial open {symbol} {side} — filled ${report.filled_usd:.1f} "
                f"/ target ${sized.notional_usd:.1f}  notes={report.notes}"
            )
            if report.filled_usd <= 0:
                return

        # Используем реальную цену исполнения из fill'ов, не reference
        actual_entry = report.avg_fill_price or price
        size_contracts = report.filled_usd / actual_entry if actual_entry > 0 else 0
        # D1 (Fable): primary signal = тот, чей вклад в conviction максимален
        # (abs(signal_value × weight)). Используется для signal-specific time_stop.
        primary = None
        max_contrib = 0.0
        for name, val in result.breakdown.items():
            w = self.combiner.weights.get(name, 0.0)
            contrib = abs(val * w)
            if contrib > max_contrib:
                max_contrib = contrib
                primary = name
        from ..core.state import Position
        pos = Position(
            symbol=symbol, side=side, entry_price=actual_entry,
            size_contracts=size_contracts,
            notional_usd=report.filled_usd if side == "long" else -report.filled_usd,
            opened_ts=time.time(),
            open_fees_usd=report.total_fees_usd,
            peak_price=actual_entry,
            primary_signal=primary,
        )
        self.state.positions[symbol] = pos
        await self.db.save_position(pos)

        order_ids = ",".join(o.order_id for o in report.orders)
        await self.db.log_trade(
            symbol=symbol, side=side, action="open",
            price=actual_entry, size_contracts=size_contracts,
            notional_usd=report.filled_usd,
            conviction=result.conviction,
            reason=f"[{report.strategy}] fees=${report.total_fees_usd:.3f} " + ",".join(
                f"{k}={v:+.2f}" for k, v in result.breakdown.items() if abs(v) > 0.01
            ),
            exchange_order_id=order_ids,
        )
        await self.alerter.send(
            f"🟢 open {side.upper()} {symbol}  conv={result.conviction:+.2f}  "
            f"strategy={report.strategy}  size=${report.filled_usd:.1f}  "
            f"@ ${actual_entry:.4f}"
        )

    async def _manage_open_position(self, symbol: str, market_state) -> None:
        """Проверка стопа/тейка/time-stop на открытой позиции.
        Использует cfg.stops: atr_mult_stop/take применены как % движения
        (2× / 3× → 2% / 3%), time_stop_hours по часам удержания."""
        pos = self.state.positions.get(symbol)
        if not pos:
            return
        price = market_state.last_price(symbol)
        if price is None or price <= 0 or pos.entry_price <= 0:
            return

        cfg = self.gates.cfg.stops
        atr = market_state.atr(symbol, period=cfg.atr_period, timeframe=cfg.atr_timeframe)
        # D1 (Fable): signal-specific time_stop. Fallback на cfg.time_stop_hours.
        time_stop = cfg.time_stop_hours
        if pos.primary_signal and pos.primary_signal in cfg.time_stop_by_signal:
            time_stop = cfg.time_stop_by_signal[pos.primary_signal]
        from .exit_rules import evaluate_exit
        decision = evaluate_exit(
            side=pos.side, entry_price=pos.entry_price, current_price=price,
            opened_ts=pos.opened_ts, now_ts=time.time(), atr=atr,
            atr_mult_stop=cfg.atr_mult_stop, atr_mult_take=cfg.atr_mult_take,
            time_stop_hours=time_stop,
            peak_price=pos.peak_price,
            trailing_trigger_atr=cfg.trailing_trigger,
            trailing_distance_atr=cfg.trailing_distance,
            partial_take_atr=cfg.atr_mult_take * 0.6,
            partial_take_fraction=cfg.partial_take_frac,
        )
        direction = 1 if pos.side == "long" else -1
        change_pct = decision.change_pct
        reason = decision.reason
        # Обновляем peak всегда (для будущего trailing)
        if decision.new_peak_price is not None:
            pos.peak_price = decision.new_peak_price
        if not decision.should_exit:
            pos.peak_pnl_usd = (price - pos.entry_price) * pos.size_contracts * direction
            return

        # закрываем через router с reduce_only → market tap
        req = OrderRequest(
            symbol=symbol,
            side="short" if pos.side == "long" else "long",
            notional_usd=abs(pos.notional_usd),
            reference_price=price,
            reduce_only=True,
            urgency="immediate",
            client_tag=f"close:{symbol}",
        )
        report = await self.router.execute(req)
        if report.filled_usd <= 0:
            return  # fill не состоялся — оставляем позицию до следующего тика

        # Используем реальную цену выхода и учитываем обе комиссии
        actual_exit = report.avg_fill_price or price
        close_fees  = report.total_fees_usd
        gross_pnl = (actual_exit - pos.entry_price) * pos.size_contracts * direction
        pnl_usd = gross_pnl - pos.open_fees_usd - close_fees
        self.state.realized_pnl_usd += pnl_usd
        order_ids = ",".join(o.order_id for o in report.orders)

        await self.db.log_trade(
            symbol=symbol, side=pos.side, action="close",
            price=actual_exit, size_contracts=pos.size_contracts,
            notional_usd=abs(pos.notional_usd),
            realized_pnl_usd=pnl_usd,
            conviction=None,
            reason=f"{reason} | gross=${gross_pnl:+.3f} fees=${pos.open_fees_usd + close_fees:.3f}",
            exchange_order_id=order_ids,
        )
        self.state.positions.pop(symbol, None)
        await self.db.delete_position(symbol)
        await self.alerter.send(
            f"🔴 close {pos.side.upper()} {symbol}  net_pnl=${pnl_usd:+.2f}  "
            f"({change_pct*100:+.2f}%)  gross=${gross_pnl:+.2f} fees=${pos.open_fees_usd + close_fees:.3f}  "
            f"reason={reason}"
        )
