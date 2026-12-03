"""PositionLedger — in-memory map of *public* Hyperliquid positions and the
price levels at which they get force-closed.

Hyperliquid's clearinghouse is transparent: `POST /info {"type":"clearinghouseState",
"user": <addr>}` returns any account's positions, margin and `liquidationPx`.
The trades feed prints both counterparties of every fill (`users: [buyer, seller]`),
so the address universe is discoverable. Nothing here needs keys or paid data.

This module is pure and synchronous (no I/O) so it is unit-testable and can be
replayed. I/O lives in `ledger_poller.py`.

What it answers, per symbol, at the current mark price:

    fuel_dn[b]   USD of LONG  positions whose liquidation level sits within
                 b bps BELOW mark  (forced SELL flow still ahead on a drop)
    fuel_up[b]   USD of SHORT positions whose liquidation level sits within
                 b bps ABOVE mark  (forced BUY flow still ahead on a rise)
    swept_dn[w]  USD of LONG  positions whose level was crossed in the last w s
    swept_up[w]  same for SHORTs
    coverage     share of exchange open interest the ledger can see

Liquidation level per position
------------------------------
Isolated margin: the venue's `liquidationPx` is exact and used as is.

Cross margin: the venue's `liquidationPx` answers "where does THIS coin have to
go, all other coins frozen, for the account to hit maintenance margin". For an
account holding several correlated coins that overstates the distance badly
(live example: a 5-leg short book showed BTC liq +78% away while a uniform
move of +25% liquidates the account). With

    S   margin available = account value - maintenance margin
    N_j signed notional of leg j            m_j 1 / (2 * maxLeverage_j)
    a_j = N_j * (1 - m_j * sign_j)

the account is liquidated when  S + sum_j a_j * r_j <= 0.  A single-coin shock
gives the venue number  x_0 = -S / a_i. If the other legs co-move with beta
`joint_beta`, the shock that kills the account is
x_b = -S / (a_i + beta * sum_{j != i} a_j), i.e.

    dist_eff = dist_venue * a_i / (a_i + beta * (A - a_i)),   A = sum_j a_j

The venue number stays the anchor and only the co-movement ratio is applied.
S is never taken from `accountValue - crossMaintenanceMarginUsed`: on a crawl
of the richest accounts that reproduced the venue level to the cent for
perp-only accounts but was 2-20x too small for about half of all legs —
collateral held outside the perp clearinghouse (spot balances under unified
margin) backs those positions and is invisible in this endpoint. Using the
perp-only S would paint phantom levels right next to the mark. Where S is
needed (legs for which the venue reports no single-coin level) it is implied
from the venue levels of the account's other legs:  S = (1 - liq_j / px_j) * a_j.

Legs that *gain* when the account dies (hedges) get no level.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

BANDS_BPS: tuple[int, ...] = (25, 50, 100, 200, 500)
SWEEP_WINDOWS_S: tuple[int, ...] = (60, 300, 900)

# A co-movement ratio above this means the leg sits in a tightly hedged book:
# the effective level is too model-dependent to put on the map.
MAX_COMOVE_RATIO = 4.0

# A refuted crossing is re-armed only after price retreats this far from the level.
REFUTE_RESET_DIST = 0.002

# Re-poll delay after a crossing: polling in the same block as the trigger
# would see the position still open and wrongly refute it.
URGENT_DELAY_CROSS_S = 2.0
URGENT_DELAY_FILL_S  = 1.0
CONFIRM_WATCH_S      = 120.0

# A crossing nobody re-checked within this time stops counting as swept until a
# re-poll confirms it. Keeps a throttled / dead poller from leaving phantom
# "burnt" notional in the features.
PENDING_TTL_S        = 30.0
URGENT_BIG_USD       = 50_000.0


def _f(x, default: float = 0.0) -> float:
    try:
        if x is None:
            return default
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


@dataclass(slots=True)
class SweepEvent:
    ts:       float
    symbol:   str
    side:     str            # "long" | "short" — side of the position that was crossed
    notional: float          # USD at the mark that crossed it
    addr:     str
    liq_px:   float
    data_age_s: float        # how old the account snapshot was at crossing
    status:   str = "pending"   # pending | confirmed | refuted | stale


@dataclass(slots=True)
class LedgerPosition:
    symbol:       str
    szi:          float          # signed size in base units, long > 0
    entry_px:     float
    ref_px:       float          # mark at fetch time
    notional:     float          # |szi| * ref_px
    leverage:     float
    isolated:     bool
    liq_px_venue: float | None   # as reported (single-coin shock)
    liq_px:       float | None   # effective level used on the map; None = no level
    fetched_ts:   float
    crossed_ts:   float | None = None
    cross_refuted: bool = False  # last crossing was disproved by a re-poll
    sweep:        SweepEvent | None = None

    @property
    def side(self) -> str:
        return "long" if self.szi > 0 else "short"

    def distance(self, mark: float) -> float | None:
        """Adverse distance to the level as a fraction of mark.
        > 0: level not reached yet; <= 0: mark is through the level."""
        if self.liq_px is None or mark <= 0:
            return None
        if self.szi > 0:
            return 1.0 - self.liq_px / mark
        return self.liq_px / mark - 1.0


@dataclass(slots=True)
class LedgerAccount:
    addr:          str
    account_value: float
    maint_margin:  float
    total_ntl:     float
    n_positions:   int                       # all coins, not only tracked ones
    fetched_ts:    float
    positions:     dict[str, LedgerPosition] = field(default_factory=dict)
    traded_since_poll_usd: float = 0.0       # set by the poller from the trades feed
    polls:         int = 0


@dataclass(slots=True)
class MapScan:
    symbol:   str
    ts:       float
    mark:     float
    fuel_dn:  tuple[float, ...]   # per BANDS_BPS, cumulative
    fuel_up:  tuple[float, ...]
    long_sz:  float               # base units, positions younger than coverage_age_s
    short_sz: float
    n_pos:    int
    n_fresh:  int
    n_crossed_new: int
    # Recorded for research only (nothing trades on these): signed USD exposure
    # by account size, and USD of positions currently losing vs their entry.
    net_small: float = 0.0        # account value <  $100k
    net_mid:   float = 0.0        # $100k .. $1M
    net_whale: float = 0.0        # >= $1M
    uw_long:   float = 0.0        # longs with entry above mark
    uw_short:  float = 0.0        # shorts with entry below mark


def parse_clearinghouse_state(
    addr: str, raw, ts: float, symbols: frozenset[str] | set[str],
    joint_beta: float = 0.8,
) -> LedgerAccount | None:
    """Venue JSON → LedgerAccount. Returns None on a malformed payload.
    Only legs in `symbols` are kept, but every leg enters the co-movement sum."""
    if not isinstance(raw, dict):
        return None
    aps = raw.get("assetPositions")
    if not isinstance(aps, list):
        return None
    summ  = raw.get("marginSummary") or {}
    m_cross = _f(raw.get("crossMaintenanceMarginUsed"))

    legs: list[tuple[str, float, float, float, float, bool, dict]] = []
    a_cross_total = 0.0
    implied_slack: list[float] = []
    for ap in aps:
        p = ap.get("position") if isinstance(ap, dict) else None
        if not isinstance(p, dict):
            continue
        szi = _f(p.get("szi"))
        pv  = _f(p.get("positionValue"))
        coin = p.get("coin")
        if szi == 0.0 or pv <= 0.0 or not isinstance(coin, str):
            continue
        lev = p.get("leverage") if isinstance(p.get("leverage"), dict) else {}
        isolated = lev.get("type") == "isolated"
        max_lev = _f(p.get("maxLeverage")) or _f(lev.get("value")) or 1.0
        m = 1.0 / (2.0 * max_lev)
        s = 1.0 if szi > 0 else -1.0
        a = s * pv * (1.0 - m * s)
        if not isolated:
            a_cross_total += a
            venue = _f(p.get("liquidationPx"))
            if venue > 0:
                implied_slack.append((1.0 - venue / (pv / abs(szi))) * a)
        legs.append((coin, szi, pv, s, a, isolated, p))

    # Margin available as the venue itself prices it (see module docstring).
    slack: float | None = None
    if implied_slack:
        implied_slack.sort()
        slack = implied_slack[len(implied_slack) // 2]

    acct = LedgerAccount(
        addr=addr,
        account_value=_f(summ.get("accountValue")),
        maint_margin=m_cross,
        total_ntl=_f(summ.get("totalNtlPos")),
        n_positions=len(legs),
        fetched_ts=ts,
    )

    for coin, szi, pv, s, a, isolated, p in legs:
        if coin not in symbols:
            continue
        ref_px = pv / abs(szi)
        lev = p.get("leverage") if isinstance(p.get("leverage"), dict) else {}
        venue = _f(p.get("liquidationPx"), default=0.0)
        liq_venue: float | None = venue if venue > 0 else None
        # A venue level on the wrong side of the mark means the account is
        # already below maintenance — keep it, the scan will flag it as crossed.
        liq_eff: float | None = None

        if isolated:
            liq_eff = liq_venue
        else:
            denom = a + joint_beta * (a_cross_total - a)
            if a != 0.0 and denom * a > 0.0:          # same sign → not a hedge leg
                ratio = a / denom
                if ratio <= MAX_COMOVE_RATIO:
                    if liq_venue is not None:
                        d_venue = liq_venue / ref_px - 1.0
                        d_eff = d_venue * ratio
                    else:
                        # venue says "this coin alone cannot liquidate me";
                        # a joint move still can.
                        d_eff = -slack / denom if (slack is not None and slack > 0) else None
                    if d_eff is not None and -0.9 < d_eff < 5.0 and d_eff * s < 0:
                        liq_eff = ref_px * (1.0 + d_eff)
                    elif d_eff is not None and liq_venue is not None and d_eff * s >= 0:
                        liq_eff = liq_venue           # already through: keep venue level

        acct.positions[coin] = LedgerPosition(
            symbol=coin, szi=szi, entry_px=_f(p.get("entryPx")), ref_px=ref_px,
            notional=pv, leverage=_f(lev.get("value"), 1.0), isolated=isolated,
            liq_px_venue=liq_venue, liq_px=liq_eff, fetched_ts=ts,
        )
    return acct


class PositionLedger:
    """Positions of every account the poller has seen, indexed by symbol."""

    def __init__(
        self,
        symbols: list[str],
        joint_beta: float = 0.8,
        fresh_age_s: float = 3600.0,       # older snapshots do not enter fuel / sweeps
        coverage_age_s: float = 43_200.0,  # older snapshots do not enter coverage
        min_position_usd: float = 500.0,
        scan_interval_s: float = 1.0,
        live_cross_gap_s: float = 30.0,    # crossing counts only if the previous scan is this recent
    ):
        self.symbols = list(symbols)
        self.symset: frozenset[str] = frozenset(symbols)
        self.joint_beta = joint_beta
        self.fresh_age_s = fresh_age_s
        self.coverage_age_s = coverage_age_s
        self.min_position_usd = min_position_usd
        self.scan_interval_s = scan_interval_s
        self.live_cross_gap_s = live_cross_gap_s

        self.accounts: dict[str, LedgerAccount] = {}
        self._by_symbol: dict[str, dict[str, LedgerPosition]] = {s: {} for s in symbols}
        self._sweeps: dict[str, deque[SweepEvent]] = {s: deque(maxlen=5000) for s in symbols}
        # (ts, liquidated_side, usd) — taker fills by accounts at/through their level
        self._forced_fills: dict[str, deque[tuple[float, str, float]]] = {
            s: deque(maxlen=5000) for s in symbols
        }
        self._scan: dict[str, MapScan] = {}
        self._prev_mark: dict[str, tuple[float, float]] = {}   # symbol → (ts, mark)
        # (not_before_ts, addr) — accounts the poller must re-check out of turn.
        # Two lanes: in a market-wide flush hundreds of dust accounts cross at
        # once and must not delay the re-check of the positions that matter.
        self.urgent: deque[tuple[float, str]] = deque()
        self.urgent_small: deque[tuple[float, str]] = deque()
        self._urgent_set: set[str] = set()
        self.counters: dict[str, int] = {
            "accounts_applied": 0, "cross_pending": 0, "cross_confirmed": 0,
            "cross_refuted": 0, "cross_stale": 0, "forced_fills": 0,
        }

    # ─── ingest ──────────────────────────────────────────────────────────

    def apply_state(self, addr: str, raw, ts: float) -> LedgerAccount | None:
        acct = parse_clearinghouse_state(addr, raw, ts, self.symset, self.joint_beta)
        if acct is None:
            return None
        self.apply_account(acct)
        return acct

    def apply_account(self, acct: LedgerAccount) -> None:
        """Replace an account snapshot; resolve crossings the old one had open."""
        old = self.accounts.get(acct.addr)
        if old is not None:
            acct.polls = old.polls
            for sym, op in old.positions.items():
                np_ = acct.positions.get(sym)
                same_side = np_ is not None and (np_.szi > 0) == (op.szi > 0)
                ev = op.sweep
                if ev is not None and ev.status in ("pending", "stale"):
                    pending = ev.status == "pending"
                    # venue liquidates >$100k positions in slices (20% first),
                    # so a >=10% cut already counts as "it happened"
                    cut = 1.0 if not same_side else 1.0 - abs(np_.szi) / abs(op.szi)
                    if cut >= 0.10:
                        # A `stale` crossing still counts when we watched it
                        # resolve in real time: fresh snapshot, gone within 2 min
                        # (this is the 80% remainder of a sliced liquidation).
                        watched = (ev.data_age_s <= CONFIRM_WATCH_S
                                   and acct.fetched_ts - ev.ts <= CONFIRM_WATCH_S)
                        if pending or watched:
                            ev.status = "confirmed"
                            ev.notional *= cut
                            self.counters["cross_confirmed"] += 1
                    else:
                        # position survived its level: our level was wrong (hedged
                        # book, margin top-up, stale mark). Mute it until price
                        # moves back, otherwise every scan re-flags it.
                        if pending:
                            ev.status = "refuted"
                            self.counters["cross_refuted"] += 1
                        np_.cross_refuted = True
                elif op.cross_refuted and same_side:
                    np_.cross_refuted = True
                self._by_symbol[sym].pop(acct.addr, None)
        acct.polls += 1
        self.accounts[acct.addr] = acct
        for sym, pos in acct.positions.items():
            if pos.notional >= self.min_position_usd:
                self._by_symbol[sym][acct.addr] = pos
        self._urgent_set.discard(acct.addr)
        self.counters["accounts_applied"] += 1

    def on_taker_fill(self, addr: str, symbol: str, taker_is_buy: bool,
                      notional: float, ts: float) -> None:
        """Trades-feed join: a taker fill that reduces a position which is at or
        within 1% of its level is forced-exit flow observed in real time."""
        pos = self._by_symbol.get(symbol, {}).get(addr)
        if pos is None:
            return
        reduces = (pos.szi > 0 and not taker_is_buy) or (pos.szi < 0 and taker_is_buy)
        if not reduces:
            return
        prev = self._prev_mark.get(symbol)
        d = pos.distance(prev[1]) if prev else None
        if pos.crossed_ts is not None or (d is not None and d <= 0.01):
            self._forced_fills[symbol].append((ts, pos.side, notional))
            self.counters["forced_fills"] += 1
            self._push_urgent(addr, ts + URGENT_DELAY_FILL_S, pos.notional)

    def _push_urgent(self, addr: str, not_before: float, notional: float) -> None:
        if addr not in self._urgent_set:
            self._urgent_set.add(addr)
            lane = self.urgent if notional >= URGENT_BIG_USD else self.urgent_small
            lane.append((not_before, addr))

    def pop_urgent(self, now: float) -> str | None:
        """Next account due for an out-of-turn re-poll (big positions first), or None."""
        for lane in (self.urgent, self.urgent_small):
            while lane:
                not_before, addr = lane[0]
                if addr not in self._urgent_set:      # already refreshed meanwhile
                    lane.popleft()
                    continue
                if not_before > now:
                    break
                lane.popleft()
                self._urgent_set.discard(addr)
                return addr
        return None

    # ─── scan ────────────────────────────────────────────────────────────

    def on_mark(self, symbol: str, mark: float | None, now: float) -> MapScan | None:
        """Feed the current mark price. Throttled; cheap to call on every ctx tick."""
        if mark is None or mark <= 0 or symbol not in self._by_symbol:
            return self._scan.get(symbol)
        last = self._scan.get(symbol)
        if last is not None and now - last.ts < self.scan_interval_s:
            return last
        return self.scan(symbol, mark, now)

    def scan(self, symbol: str, mark: float, now: float) -> MapScan:
        prev = self._prev_mark.get(symbol)
        live = prev is not None and (now - prev[0]) <= self.live_cross_gap_s
        prev_mark = prev[1] if prev else mark

        nb = len(BANDS_BPS)
        fuel_dn = [0.0] * nb
        fuel_up = [0.0] * nb
        long_sz = short_sz = 0.0
        net_small = net_mid = net_whale = uw_long = uw_short = 0.0
        n_fresh = n_new = 0
        positions = self._by_symbol[symbol]
        accounts = self.accounts

        for addr, pos in positions.items():
            age = now - pos.fetched_ts
            if age <= self.coverage_age_s:
                if pos.szi > 0:
                    long_sz += pos.szi
                    if pos.entry_px > mark:
                        uw_long += pos.szi * mark
                else:
                    short_sz -= pos.szi
                    if 0 < pos.entry_px < mark:
                        uw_short -= pos.szi * mark
                acct = accounts.get(addr)
                av = acct.account_value if acct is not None else 0.0
                if av >= 1_000_000:
                    net_whale += pos.szi * mark
                elif av >= 100_000:
                    net_mid += pos.szi * mark
                else:
                    net_small += pos.szi * mark
            if age > self.fresh_age_s or pos.liq_px is None:
                continue
            n_fresh += 1
            d = pos.distance(mark)
            if d is None:
                continue
            if d > 0:
                if pos.cross_refuted and d > REFUTE_RESET_DIST:
                    pos.cross_refuted = False
                if pos.crossed_ts is not None:
                    continue            # crossed earlier, waiting for the re-poll
                bps = d * 10_000
                usd = abs(pos.szi) * mark
                target = fuel_dn if pos.szi > 0 else fuel_up
                for k in range(nb - 1, -1, -1):
                    if bps <= BANDS_BPS[k]:
                        target[k] += usd
                    else:
                        break
                continue

            # mark is through the level
            if pos.cross_refuted or pos.crossed_ts is not None:
                continue
            pos.crossed_ts = now
            # "live" crossing = the level was intact both at the previous scan's
            # mark and at the snapshot's own mark; otherwise we only learned
            # about something that had already happened.
            d_prev = pos.distance(prev_mark)
            d_ref  = pos.distance(pos.ref_px)
            was_safe = (d_prev is not None and d_prev > 0
                        and d_ref is not None and d_ref > 0)
            ev = SweepEvent(
                ts=now, symbol=symbol, side=pos.side, notional=abs(pos.szi) * mark,
                addr=addr, liq_px=pos.liq_px, data_age_s=age,
                status="pending" if (live and was_safe) else "stale",
            )
            pos.sweep = ev
            self._sweeps[symbol].append(ev)
            self.counters["cross_pending" if ev.status == "pending" else "cross_stale"] += 1
            self._push_urgent(addr, now + URGENT_DELAY_CROSS_S, ev.notional)
            n_new += 1

        scan = MapScan(
            symbol=symbol, ts=now, mark=mark,
            fuel_dn=tuple(fuel_dn), fuel_up=tuple(fuel_up),
            long_sz=long_sz, short_sz=short_sz,
            n_pos=len(positions), n_fresh=n_fresh, n_crossed_new=n_new,
            net_small=net_small, net_mid=net_mid, net_whale=net_whale,
            uw_long=uw_long, uw_short=uw_short,
        )
        self._scan[symbol] = scan
        self._prev_mark[symbol] = (now, mark)
        return scan

    # ─── queries ─────────────────────────────────────────────────────────

    def last_scan(self, symbol: str) -> MapScan | None:
        return self._scan.get(symbol)

    @staticmethod
    def _counts(ev: SweepEvent, now: float, confirmed_only: bool = False) -> bool:
        if ev.status == "confirmed":
            return True
        return (ev.status == "pending" and not confirmed_only
                and now - ev.ts <= PENDING_TTL_S)

    def swept(self, symbol: str, side: str, window_s: float, now: float,
              confirmed_only: bool = False) -> float:
        """USD of `side` positions crossed in the last window. A crossing counts
        once a re-poll confirmed it, or provisionally for its first
        PENDING_TTL_S seconds; refuted and stale ones never count."""
        total = 0.0
        cutoff = now - window_s
        for ev in reversed(self._sweeps[symbol]):
            if ev.ts < cutoff:
                break
            if ev.side == side and self._counts(ev, now, confirmed_only):
                total += ev.notional
        return total

    def last_sweep_age(self, symbol: str, side: str, now: float,
                       max_age_s: float = 900.0) -> float | None:
        """Seconds since the latest counted crossing on `side`; None if there
        was none in the last `max_age_s`."""
        for ev in reversed(self._sweeps[symbol]):
            age = now - ev.ts
            if age > max_age_s:
                return None
            if ev.side == side and self._counts(ev, now):
                return max(0.0, age)
        return None

    def forced_fills(self, symbol: str, side: str, window_s: float, now: float) -> float:
        cutoff = now - window_s
        total = 0.0
        for ts, s, usd in reversed(self._forced_fills[symbol]):
            if ts < cutoff:
                break
            if s == side:
                total += usd
        return total

    def features(self, symbol: str, now: float, oi_base: float | None = None) -> dict | None:
        """Flat feature row from the last scan. None until the first scan."""
        sc = self._scan.get(symbol)
        if sc is None:
            return None
        row: dict = {
            "ledger_ts": sc.ts, "mark": sc.mark,
            "n_pos": sc.n_pos, "n_fresh": sc.n_fresh,
            "long_usd": sc.long_sz * sc.mark, "short_usd": sc.short_sz * sc.mark,
        }
        if oi_base and oi_base > 0:
            row["cov_long"]  = min(sc.long_sz / oi_base, 1.5)
            row["cov_short"] = min(sc.short_sz / oi_base, 1.5)
        else:
            row["cov_long"] = row["cov_short"] = None
        for k, b in enumerate(BANDS_BPS):
            row[f"fuel_dn_{b}"] = sc.fuel_dn[k]
            row[f"fuel_up_{b}"] = sc.fuel_up[k]
        for w in SWEEP_WINDOWS_S:
            row[f"swept_dn_{w}"] = self.swept(symbol, "long", w, now)
            row[f"swept_up_{w}"] = self.swept(symbol, "short", w, now)
        row["conf_dn_300"] = self.swept(symbol, "long", 300, now, confirmed_only=True)
        row["conf_up_300"] = self.swept(symbol, "short", 300, now, confirmed_only=True)
        row["ffill_dn_300"] = self.forced_fills(symbol, "long", 300, now)
        row["ffill_up_300"] = self.forced_fills(symbol, "short", 300, now)
        row["net_usd_small"] = sc.net_small
        row["net_usd_mid"]   = sc.net_mid
        row["net_usd_whale"] = sc.net_whale
        row["uw_long_usd"]   = sc.uw_long
        row["uw_short_usd"]  = sc.uw_short
        return row

    def account_risk(self, acct: LedgerAccount, marks: dict[str, float]) -> tuple[float | None, float]:
        """(nearest adverse distance over tracked legs, USD of that leg).
        Used by the poller to decide how often to refresh the account."""
        best: float | None = None
        ntl = 0.0
        for sym, pos in acct.positions.items():
            mark = marks.get(sym) or pos.ref_px
            d = pos.distance(mark)
            if d is None:
                continue
            if pos.cross_refuted:
                d = max(d, 0.015)      # our level was wrong: no reason to hammer it
            if best is None or d < best:
                best, ntl = d, abs(pos.szi) * mark
        return best, ntl

    def stats(self) -> dict:
        n_with_pos = sum(1 for a in self.accounts.values() if a.positions)
        return {
            "accounts": len(self.accounts),
            "accounts_with_tracked_pos": n_with_pos,
            "positions": {s: len(p) for s, p in self._by_symbol.items()},
            "urgent_queue": len(self.urgent) + len(self.urgent_small),
            **self.counters,
        }

    # ─── persistence ─────────────────────────────────────────────────────

    def to_dict(self) -> dict:
        out: dict = {}
        for addr, a in self.accounts.items():
            out[addr] = [
                a.account_value, a.maint_margin, a.total_ntl, a.n_positions, a.fetched_ts,
                [[p.symbol, p.szi, p.entry_px, p.ref_px, p.leverage, int(p.isolated),
                  p.liq_px_venue, p.liq_px] for p in a.positions.values()],
            ]
        return {"v": 1, "joint_beta": self.joint_beta, "accounts": out}

    def load_dict(self, data: dict) -> int:
        """Restore snapshots saved by to_dict(). Crossing state is not restored:
        anything that crossed while we were down is flagged `stale`, not counted."""
        if not isinstance(data, dict) or data.get("v") != 1:
            return 0
        n = 0
        for addr, row in (data.get("accounts") or {}).items():
            try:
                av, mm, ntl, npos, ts, plist = row
                acct = LedgerAccount(addr=addr, account_value=float(av), maint_margin=float(mm),
                                     total_ntl=float(ntl), n_positions=int(npos), fetched_ts=float(ts))
                for sym, szi, entry, ref, lev, iso, lv, le in plist:
                    if sym not in self.symset:
                        continue
                    acct.positions[sym] = LedgerPosition(
                        symbol=sym, szi=float(szi), entry_px=float(entry), ref_px=float(ref),
                        notional=abs(float(szi)) * float(ref), leverage=float(lev),
                        isolated=bool(iso), liq_px_venue=lv, liq_px=le, fetched_ts=float(ts),
                    )
            except (TypeError, ValueError):
                continue
            self.accounts[addr] = acct
            for sym, pos in acct.positions.items():
                if pos.notional >= self.min_position_usd:
                    self._by_symbol[sym][addr] = pos
            n += 1
        return n
