"""LedgerPoller — keeps PositionLedger fresh under a fixed REST budget.

Address discovery (no keys, no paid feeds):
  1. Leaderboard file (what the venue's own frontend loads): ~47k accounts with
     account value. Seeds the universe richest-first. Undocumented endpoint —
     if it disappears the poller keeps working on (2) alone, only slower.
  2. Trades feed: every fill prints `users: [buyer, seller]`. Anyone who opens a
     position after we start is seen at entry.

Budget: `clearinghouseState` costs weight 2 of the 1200/min per-IP REST budget
(shared with everything else this host does against the venue), i.e. at most
10 req/s. Two rates, both inside that budget:
  rate_per_s        steady state (default 4.0 = 480 weight/min, 40%)
  sweep_rate_per_s  cold start only, while never-polled accounts are queued
                    (default 7.0 = 840 weight/min, 70%)
On HTTP 429 the poller pauses, backs off exponentially and runs at half rate
for ten minutes. It does not try to get around a throttle: one host, one IP.
Past this budget the venue's own answer is a local node with `--serve-info`
(serves clearinghouseState without the public limits; 16 vCPU / 128 GB).

Scheduling: an account's refresh interval shrinks with its distance to
liquidation (15 s inside 0.5%, 6 h beyond 10%), so the part of the map that
matters is seconds old while the rest costs almost nothing. Accounts whose
level was just crossed jump the queue (ledger.urgent).
"""
from __future__ import annotations

import asyncio
import heapq
import json
import logging
import math
import os
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

import httpx

from .position_ledger import PositionLedger

log = logging.getLogger("perp_lab.ledger")

LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
# Row = {"ethAddress": .., "accountValue": .., "windowPerformances": [["day", {pnl, roi, vlm}], ..]}
# The optional tail picks the first "vlm" after the address = the day window.
_LB_ROW = re.compile(
    rb'"ethAddress":\s*"(0x[0-9a-fA-F]{40})",\s*"accountValue":\s*"(-?[0-9.]+)"'
    rb'(?:[^{}]{0,200}\{[^{}]{0,200}?"vlm":\s*"([0-9.]+)")?'
)
_ADDR = re.compile(r"^0x[0-9a-f]{40}$")

# Poll-order hint = max(account value, day volume). Rich accounts give open-
# interest coverage, active ones hold the positions near a liquidation level.
# Measured on 4,000 crawled accounts (2026-12-04): the first 5,000 seeds in this
# order contain 97% of the USD found within 5% of a level and all of the
# coverage; ordered by value alone they contain 30%, by value + 5% of volume 62%.
LB_VLM_QUALIFY_X = 20.0     # day volume >= 20 x min_account_usd also qualifies
MAX_RATE_PER_S = 9.0
SWEEP_BACKLOG_MIN = 50      # fewer never-polled accounts than this = cold start is over
SEED_ORDER_VERSION = 2      # bump when the hint formula changes: forces a re-seed on load
# An address seen trading right now is the best predictor of a position we do
# not know yet: its traded notional counts this many times in the poll order.
LIVE_TRADE_HINT_X = 5.0


def parse_leaderboard(blob: bytes, min_account_usd: float, max_accounts: int) -> list[tuple[str, float]]:
    """→ [(address, hint_usd)] sorted by hint, best first.
    Regex scan instead of json.loads: the file is ~40 MB and building the
    object tree would cost several hundred MB for three fields per row."""
    rows: list[tuple[str, float]] = []
    for m in _LB_ROW.finditer(blob):
        try:
            av = float(m.group(2))
            vlm = float(m.group(3)) if m.group(3) else 0.0
        except ValueError:
            continue
        if av >= min_account_usd or vlm >= LB_VLM_QUALIFY_X * min_account_usd:
            rows.append((m.group(1).decode().lower(), max(av, vlm, 0.0)))
    rows.sort(key=lambda r: -r[1])
    return rows[:max_accounts]


def refresh_interval_s(dist: float | None, ntl: float, traded_usd: float, has_pos: bool) -> float:
    """How stale an account snapshot may get, given how close it is to its level."""
    if not has_pos:
        # flat in our symbols; if it trades size, it may have just opened something
        return 600.0 if traded_usd >= 25_000 else 43_200.0
    if dist is None:
        base = 7_200.0            # has legs but none with a level (hedged / low leverage)
    elif dist <= 0.005:
        base = 15.0
    elif dist <= 0.01:
        base = 30.0
    elif dist <= 0.02:
        base = 60.0
    elif dist <= 0.05:
        base = 300.0
    elif dist <= 0.10:
        base = 1_200.0
    else:
        base = 21_600.0
    if ntl < 10_000 and base < 3_600:
        base = max(base * 4, 60.0)      # dust near its level: not worth the budget
    if traded_usd >= max(25_000.0, 0.2 * ntl):
        # it traded since we looked, the snapshot is known to be wrong
        base = min(base, 120.0 if (dist is not None and dist <= 0.15) else 900.0)
    return base


class LedgerPoller:
    def __init__(
        self,
        ledger: PositionLedger,
        endpoint: str,
        mark_fn: Callable[[str], float | None],
        *,
        rate_per_s: float = 4.0,
        sweep_rate_per_s: float = 7.0,
        sweep_grace_s: float = 60.0,
        concurrency: int = 6,
        plan_interval_s: float = 4.0,
        refresh_share: float = 0.6,
        seed_min_account_usd: float = 10_000.0,
        seed_max_accounts: int = 20_000,
        seed_refresh_s: float = 86_400.0,
        discover_min_usd: float = 5_000.0,
        state_path: str | os.PathLike | None = None,
        leaderboard_url: str = LEADERBOARD_URL,
        client: httpx.AsyncClient | None = None,
    ):
        self.ledger = ledger
        self._info_url = endpoint.rstrip("/") + "/info"
        self._mark_fn = mark_fn
        # hard ceiling 9 req/s = 1080 weight/min: never plan to use the whole
        # per-IP budget, other calls from this host need room
        self.rate_per_s = min(MAX_RATE_PER_S, max(0.1, rate_per_s))
        self.sweep_rate_per_s = min(MAX_RATE_PER_S, max(self.rate_per_s, sweep_rate_per_s))
        self.sweep_grace_s = sweep_grace_s
        self.concurrency = max(1, concurrency)
        self.plan_interval_s = plan_interval_s
        self.refresh_share = refresh_share
        self.seed_min_account_usd = seed_min_account_usd
        self.seed_max_accounts = seed_max_accounts
        self.seed_refresh_s = seed_refresh_s
        self.discover_min_usd = discover_min_usd
        self.state_path = Path(state_path) if state_path else None
        self.leaderboard_url = leaderboard_url
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, connect=5.0),
            limits=httpx.Limits(max_connections=self.concurrency + 2),
        )

        self._unpolled: dict[str, float] = {}     # addr → priority hint (USD)
        self._seen_usd: dict[str, float] = {}     # traded volume of not-yet-promoted addrs
        self._fails: dict[str, int] = {}
        self._dead: set[str] = set()
        self._inflight: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._backoff_until = 0.0
        self._backoff_s = 0.0
        self._slow_until = 0.0
        self._last_seed_ts = 0.0
        self.started_ts = time.time()
        self.counters: dict[str, int] = {
            "polls_ok": 0, "polls_err": 0, "throttled": 0, "urgent_polls": 0,
            "discovered": 0, "seeded": 0,
        }
        self._recent_ok: deque[float] = deque(maxlen=600)

    # ─── universe ────────────────────────────────────────────────────────

    def add_address(self, addr: str, hint_usd: float = 0.0) -> bool:
        addr = addr.lower()
        if not _ADDR.match(addr) or addr in self._dead:
            return False
        if addr in self.ledger.accounts:
            return False
        prev = self._unpolled.get(addr)
        if prev is None or hint_usd > prev:
            self._unpolled[addr] = hint_usd
        return prev is None

    async def seed_from_leaderboard(self) -> int:
        """Best effort. Returns number of new addresses."""
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0)) as c:
                r = await c.get(self.leaderboard_url)
                r.raise_for_status()
                blob = r.content
        except Exception as e:
            log.warning(f"[ledger] leaderboard seed failed ({type(e).__name__}: {e}) — "
                        f"continuing on trade-feed discovery only")
            return 0
        rows = await asyncio.to_thread(
            parse_leaderboard, blob, self.seed_min_account_usd, self.seed_max_accounts)
        del blob
        n_new = sum(1 for addr, av in rows if self.add_address(addr, av))
        self._last_seed_ts = time.time()
        self.counters["seeded"] += n_new
        log.info(f"[ledger] leaderboard seed: {len(rows)} accounts (value >= "
                 f"${self.seed_min_account_usd:,.0f} or active today), {n_new} new, "
                 f"unpolled queue={len(self._unpolled)}")
        return n_new

    def observe_trade(self, symbol: str, ts: float, price: float, size: float,
                      side: str, users) -> None:
        """Called for every (deduplicated) trade print. side = aggressor side."""
        if not isinstance(users, (list, tuple)) or len(users) != 2:
            return
        ntl = price * size
        accounts = self.ledger.accounts
        for raw_addr in users:
            if not isinstance(raw_addr, str):
                continue
            addr = raw_addr.lower()
            acct = accounts.get(addr)
            if acct is not None:
                acct.traded_since_poll_usd += ntl
            elif addr in self._unpolled:
                self._unpolled[addr] += LIVE_TRADE_HINT_X * ntl
            elif addr not in self._dead:
                seen = self._seen_usd.get(addr, 0.0) + ntl
                if seen >= self.discover_min_usd:
                    self._seen_usd.pop(addr, None)
                    if self.add_address(addr, LIVE_TRADE_HINT_X * seen):
                        self.counters["discovered"] += 1
                else:
                    self._seen_usd[addr] = seen
        if len(self._seen_usd) > 200_000:
            # keep the half that traded most; dust addresses can re-qualify later
            keep = heapq.nlargest(100_000, self._seen_usd.items(), key=lambda kv: kv[1])
            self._seen_usd = dict(keep)
        taker = users[0] if side == "buy" else users[1]
        if isinstance(taker, str):
            # local receive time, not the venue's `ts`: everything else in the
            # ledger (scans, polls, windows) runs on the local clock, and a
            # skewed host clock must not strand these in the future
            self.ledger.on_taker_fill(taker.lower(), symbol, side == "buy", ntl, time.time())

    # ─── scheduling ──────────────────────────────────────────────────────

    def _marks(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for s in self.ledger.symbols:
            try:
                m = self._mark_fn(s)
            except Exception:
                m = None
            if m and m > 0:
                out[s] = m
        return out

    def plan(self, k: int, now: float) -> list[str]:
        """Pick the next k accounts: overdue refreshes first (most overdue
        relative to their tier), the rest of the batch goes to first-time polls
        of the richest unseen accounts. Either side borrows unused slots."""
        marks = self._marks()
        ledger = self.ledger
        due: list[tuple[float, str]] = []
        for addr, acct in ledger.accounts.items():
            if addr in self._inflight:
                continue
            dist, ntl = ledger.account_risk(acct, marks)
            iv = refresh_interval_s(dist, ntl, acct.traded_since_poll_usd, bool(acct.positions))
            score = (now - acct.fetched_ts) / iv
            if score >= 1.0:
                due.append((score, addr))
        want_r = int(math.ceil(k * self.refresh_share))
        r = min(len(due), want_r)
        n = min(len(self._unpolled), k - r)
        if r + n < k:
            r = min(len(due), k - n)
        picked: list[str] = []
        if r:
            picked += [a for _, a in heapq.nlargest(r, due)]
        if n:
            fresh = heapq.nlargest(
                n + len(self._inflight),
                self._unpolled.items(), key=lambda kv: kv[1])
            picked += [a for a, _ in fresh if a not in self._inflight][:n]
        return picked

    async def poll_one(self, addr: str) -> bool:
        """Fetch one account and apply it. True on success."""
        try:
            r = await self._client.post(
                self._info_url, json={"type": "clearinghouseState", "user": addr})
            if r.status_code == 429:
                self._on_throttle()
                return False
            r.raise_for_status()
            raw = r.json()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.counters["polls_err"] += 1
            self._fail(addr)
            if self.counters["polls_err"] in (1, 10, 100) or self.counters["polls_err"] % 500 == 0:
                log.warning(f"[ledger] poll error #{self.counters['polls_err']}: "
                            f"{type(e).__name__}: {e}")
            return False
        finally:
            self._inflight.discard(addr)
        now = time.time()
        acct = self.ledger.apply_state(addr, raw, now)
        if acct is None:
            self.counters["polls_err"] += 1
            self._fail(addr)
            return False
        self._unpolled.pop(addr, None)
        self._fails.pop(addr, None)
        self.counters["polls_ok"] += 1
        self._recent_ok.append(now)
        self._backoff_s = max(0.0, self._backoff_s * 0.9 - 0.1)
        return True

    def _fail(self, addr: str) -> None:
        n = self._fails.get(addr, 0) + 1
        self._fails[addr] = n
        if n >= 5 and addr in self._unpolled:
            # never answered properly: stop spending budget on it
            self._unpolled.pop(addr, None)
            self._dead.add(addr)

    def current_rate(self, now: float) -> float:
        """Requests per second right now. The sweep rate applies only while a
        cold-start backlog exists, and not in the first minute after start
        (the trader's candle prefetch has just spent a burst of the same
        budget). After a 429 everything runs at half the steady rate."""
        if now < self._slow_until:
            return self.rate_per_s * 0.5
        if (len(self._unpolled) >= SWEEP_BACKLOG_MIN
                and now - self.started_ts >= self.sweep_grace_s):
            return self.sweep_rate_per_s
        return self.rate_per_s

    def _on_throttle(self) -> None:
        self.counters["throttled"] += 1
        now = time.time()
        if now < self._backoff_until:
            return      # in-flight siblings of the request that already tripped it
        self._backoff_s = min(120.0, max(5.0, self._backoff_s * 2))
        self._backoff_until = now + self._backoff_s
        self._slow_until = now + 600.0
        log.warning(f"[ledger] HTTP 429 — pausing {self._backoff_s:.0f}s, "
                    f"half rate for 10 min (throttled={self.counters['throttled']})")

    async def run(self) -> None:
        """Main loop. Runs until cancelled; never raises anything else."""
        self.load_state()
        seed_task = asyncio.create_task(self._seed_loop())
        queue: deque[str] = deque()
        next_plan = 0.0
        self.started_ts = time.time()
        log.info(f"[ledger] poller started: steady {self.rate_per_s}/s "
                 f"({self.rate_per_s * 120:.0f} weight/min), cold-start sweep "
                 f"{self.sweep_rate_per_s}/s ({self.sweep_rate_per_s * 120:.0f} weight/min) "
                 f"of 1200 per IP, restored accounts={len(self.ledger.accounts)}")
        try:
            while True:
                now = time.time()
                if now < self._backoff_until:
                    await asyncio.sleep(min(self._backoff_until - now, 5.0))
                    continue
                rate = self.current_rate(now)
                gap = 1.0 / rate
                if len(self._inflight) >= self.concurrency:
                    await asyncio.sleep(gap)
                    continue
                try:
                    addr = self.ledger.pop_urgent(now)
                    if addr is not None:
                        self.counters["urgent_polls"] += 1
                    else:
                        # Re-plan on a timer only. An empty queue before the
                        # timer means "nothing is due": idle until then rather
                        # than rescanning every account several times a second.
                        if now >= next_plan:
                            k = max(1, int(round(rate * self.plan_interval_s)))
                            queue = deque(self.plan(k, now))
                            next_plan = now + self.plan_interval_s
                        addr = queue.popleft() if queue else None
                    if addr is not None and addr not in self._inflight:
                        self._inflight.add(addr)
                        t = asyncio.create_task(self.poll_one(addr))
                        self._tasks.add(t)
                        t.add_done_callback(self._tasks.discard)
                except Exception as e:      # a planner bug must not kill the feed
                    log.warning(f"[ledger] loop error: {type(e).__name__}: {e}")
                await asyncio.sleep(gap)
        finally:
            seed_task.cancel()
            for t in list(self._tasks):
                t.cancel()
            try:
                self.save_state()
            except Exception as e:
                log.warning(f"[ledger] final save failed: {e}")

    async def _seed_loop(self) -> None:
        while True:
            if time.time() - self._last_seed_ts >= self.seed_refresh_s:
                await self.seed_from_leaderboard()
                if self._last_seed_ts == 0.0:
                    await asyncio.sleep(900.0)      # failed: retry in 15 min
                    continue
            await asyncio.sleep(600.0)

    async def aclose(self) -> None:
        await self._client.aclose()

    # ─── persistence ─────────────────────────────────────────────────────

    def snapshot_payload(self) -> dict:
        """Copy of everything worth persisting. Call on the event loop: it
        iterates dicts the loop mutates."""
        return {
            "saved_ts": time.time(),
            "last_seed_ts": self._last_seed_ts,
            "seed_v": SEED_ORDER_VERSION,
            "ledger": self.ledger.to_dict(),
            "unpolled": dict(self._unpolled),
        }

    def write_payload(self, payload: dict) -> None:
        """Atomic JSON dump (tmp + rename). Safe to run in a worker thread."""
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        # per-writer tmp name: the periodic save runs in a worker thread and
        # may overlap the final save on shutdown
        tmp = self.state_path.with_suffix(f".tmp{threading.get_ident()}")
        with open(tmp, "w") as f:
            json.dump(payload, f, separators=(",", ":"))
        os.replace(tmp, self.state_path)

    def save_state(self) -> None:
        """Ledger snapshots + the unpolled queue. Lets a redeploy resume in
        seconds instead of re-crawling for an hour."""
        self.write_payload(self.snapshot_payload())

    def load_state(self, max_age_s: float = 172_800.0) -> int:
        if self.state_path is None or not self.state_path.exists():
            return 0
        try:
            with open(self.state_path) as f:
                payload = json.load(f)
        except Exception as e:
            log.warning(f"[ledger] state file unreadable ({e}) — starting empty")
            return 0
        if time.time() - float(payload.get("saved_ts", 0)) > max_age_s:
            log.info("[ledger] state file older than 48h — ignoring")
            return 0
        n = self.ledger.load_dict(payload.get("ledger") or {})
        for addr, hint in (payload.get("unpolled") or {}).items():
            try:
                self.add_address(addr, float(hint))
            except (TypeError, ValueError):
                continue
        self._last_seed_ts = float(payload.get("last_seed_ts", 0.0))
        if payload.get("seed_v") != SEED_ORDER_VERSION:
            self._last_seed_ts = 0.0      # queue was ranked by an older formula
        log.info(f"[ledger] restored {n} accounts, {len(self._unpolled)} unpolled from "
                 f"{self.state_path}")
        return n

    # ─── introspection ───────────────────────────────────────────────────

    def stats(self) -> dict:
        now = time.time()
        recent = sum(1 for t in self._recent_ok if now - t <= 60.0)
        return {
            "uptime_s": int(now - self.started_ts),
            "rate_per_s": round(self.current_rate(now), 2),
            "sweeping": self.current_rate(now) > self.rate_per_s,
            "sweep_eta_min": (round(len(self._unpolled) / self.sweep_rate_per_s / 60.0, 1)
                              if len(self._unpolled) >= SWEEP_BACKLOG_MIN else 0.0),
            "polls_per_min": recent,
            "weight_per_min": recent * 2,
            "unpolled": len(self._unpolled),
            "seen_not_promoted": len(self._seen_usd),
            "inflight": len(self._inflight),
            "backoff_s": round(max(0.0, self._backoff_until - now), 1),
            **self.counters,
            "ledger": self.ledger.stats(),
        }
