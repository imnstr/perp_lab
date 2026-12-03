# STRATEGY V2 — `liq_map`: forced-flow fade from the public position ledger

Status: implemented, running in paper + shadow mode, **edge unproven**.
Written 2026-12-04. Every number below is either measured (source given) or
explicitly labelled a prior.

---

## 0. Summary

1. Hyperliquid is the only major perp venue where every account's positions and
   liquidation price are public. That gives an exact, forward-looking map of
   forced flow: how many USD get market-sold or market-bought if price moves X%.
2. The signal trades one thing: after a burst of positions was force-closed
   (**burnt**), price was displaced, the crossings have stopped and little is
   left ahead (**left**), fade the move for 15–60 minutes. A liquidation tape
   shows the fire; only the ledger shows how much fuel remains.
3. Measured on live data today: the map is real and cheap to build (4,000
   accounts polled, 0 errors, 0 rate-limit hits), but forced flow close to the
   mark is small. On BTC a ~2% fast move is needed before the burnt amount is
   material. This is a low-frequency, event-driven signal, not a scalper.
4. Honest odds (prior, not measurement): ~20–25% that it survives its own kill
   criteria. It is still the best of the candidate directions because it is the
   only one whose per-event move can exceed the 7–11 bps round-trip cost and
   whose test is cheap and ends with a definite answer.
5. Nothing makes dollars at the current clip size. Mean notional per trade is
   $3.01 (§1). Judge this in bps per trade and t-stat; dollars are a capital
   decision that comes after evidence.

---

## 1. Where the system actually is

Source: `data-dumps` branch, `dumps/20261203_213513/db/trades.csv` (37 closed trades).

| metric | value |
|---|---|
| mean notional per trade | **$3.01** (min $2.01, max $4.21) |
| net PnL | −$0.10 on $111 traded = **−9.0 bps of notional** |
| gross PnL | −3.0 bps of notional |
| fees | 5.9 bps of notional |
| per-trade mean / median / sd | −18 / +0.4 / 116 bps, t = −0.97 |

(The live count has since reached 44 closed trades and −$0.27; same picture.)

Reading: gross edge is statistically zero and the loss is the fee. Size is
`equity × base_size_pct × kelly_fraction × |conviction|` = $1000 × 3% × 0.35 ×
(0.25…0.40) = $2.6–$4.2. A perfect +100 bps trade earns $0.03. "Pennies" is a
property of the sizing formula, not of any signal.

Baseline any fade must beat — measured on the 22.7 h of collected ticks
(8 symbols): fade every 5-minute displacement ≥ 1.5σ, ledger ignored, 15-minute
cooldown, n = 440:

| horizon | gross mean | t |
|---|---|---|
| 5 min | −7.7 bps | −3.3 |
| 15 min | −0.1 bps | 0.0 |
| 30 min | −2.2 bps | −0.4 |
| 60 min | −2.6 bps | −0.3 |

A blind fade loses before costs. The move continues for ~5 minutes (+7.7 bps
for the momentum side, still under the 7.3–11 bps cost) and then goes nowhere.
This is the control `liq_map` is measured against.

---

## 2. Why the three proposed directions were not taken

**Liquidation harvester via WebSocket.** The feed does not exist. Checked
2026-12-04: subscribing `{"type":"liquidations"}` returns `Error parsing JSON
into valid websocket request`; `GAPS.md` item 2 says the same. The 50–200 ms
wick is also a co-location game this stack (30 s evaluation, 5 s exits, paper
maker fills) cannot play. The useful core — forced flow is price-insensitive and
its impact reverts — is what this strategy keeps, on correct data.

**Cross-venue lead-lag.** Stated edge 2–5 bps against 7.3 bps (maker in, taker
out) to 11 bps (all taker) round trip: negative by construction at this fee
tier, before latency. The table in §1 shows the same thing from the inside.

**LLM news sniper.** Needs paid real-time feeds, competes with dedicated
millisecond news bots, and with 3–10 events a day of very different sizes it
cannot produce a significant result for months. Not paper-testable in a way
that ends.

---

## 3. Why an edge can exist here

- **Liquidations are forced, price-insensitive market orders.** Venue rules
  (docs → Trading → Liquidations): triggered on mark price when account equity
  falls under maintenance margin (half the initial margin at max leverage);
  executed as market orders into the book; positions above $100k go 20% first,
  the rest after a 30 s cooldown; below 2/3 of maintenance margin the HLP
  liquidator takes the position over.
- **Flow without information has transient impact.** Once the forced flow is
  spent, the price has no reason to stay displaced. This is the fire-sale
  result and it is what the control in §1 does *not* isolate: most
  displacements are information or momentum, only some are forced.
- **Only here can "spent" be observed.** On every other venue the liquidation
  price of open positions is private; vendors estimate it from assumed leverage.
  Here it is a field in a public response. The condition "a lot burnt, little
  left" is computable only on this venue.
- **The ledger is a sample of the whole market.** The same crowd, with the same
  entries and leverage habits, holds positions on the venues where the levels
  are hidden. The map is informative beyond this venue's own book.

What the signal does *not* claim: that this venue's liquidations move the
price by themselves (§4 shows they are small relative to turnover most of the
time), or that the information is secret (§8).

---

## 4. What was measured on the live venue (2026-12-04)

All from public endpoints, no keys. Scripts: `scripts/ledger_probe.py`.

**Plumbing**

| check | result |
|---|---|
| `trades` feed carries `users: [buyer, seller]` | yes |
| `clearinghouseState` returns `liquidationPx` per position | yes |
| rate budget: weight 2 per call, 1200 weight/min per IP (docs) | 4,000 calls at 4/s (480 weight/min): 0 errors, 0 HTTP 429 |
| leaderboard file (frontend endpoint, undocumented) | 47,348 accounts, 17.5k qualify as seeds |
| in-process run next to the trader, 2.5/s | 604 polls in 245 s, 0 errors, 0 HTTP 429, 361 extra addresses found from the trade feed |

**Two things a naive map gets wrong** (both handled, `src/data/position_ledger.py`)

1. *Hidden collateral.* Recomputing the level from perp account value and
   maintenance margin reproduces the venue's `liquidationPx` to the cent for
   perp-only accounts, but only 34% of cross legs among the 2,500 richest
   accounts match (1,200 of 3,556); for the rest the venue level is farther,
   with implied margin 2–20× the perp-only figure. Collateral outside this
   endpoint backs them. The ledger therefore anchors on the venue's number and
   never on perp-only equity (which would paint phantom levels next to the mark).
2. *Cross-margin co-movement.* The venue level assumes one coin moves and all
   others stand still. For multi-leg books that overstates the distance: among
   the 2,500 richest accounts, USD within 5% of a level is $1.0M with venue
   levels as given and $17.4M when other legs co-move with beta 0.8
   (`liq_map.joint_beta`).

**The map itself** — one snapshot, 4,000 accounts (2,500 richest + the 1,500
most active accounts under $100k), taken 36 h into a −14% BTC decline, so
nearby long levels had already been swept. Treat as an order of magnitude.

| symbol | open interest | ledger sees (L/S) | longs at risk within 1% / 2% / 5% | shorts within 1% / 2% / 5% | median 5-min volume | "material" threshold |
|---|---|---|---|---|---|---|
| BTC | $2.38B | 27% / 35% | $0.04M / $6.5M / $41.7M | $0.2M / $2.3M / $5.0M | $38M | $5.7M |
| ETH | $1.18B | 38% / 34% | 0 / $0.4M / $9.7M | 0 / 0 / $0.8M | $6.2M | $0.93M |
| SOL | $282M | 30% / 32% | 0 / 0 / $0.3M | 0 | $1.7M | $0.25M |
| HYPE | $1.15B | 35% / 28% | 0 / 0 / $0.3M | 0 / 0 / $0.1M | $3.3M | $0.49M |
| DOGE, AVAX, LINK, SUI | $10–28M each | 13–44% | ≈ 0 | ≈ 0 | $11–30k | $50k (floor) |

Who holds the levels: accounts under $100k hold 0.1–2.3% of open interest but
$40.6M of the $58M sitting within 5% of a level; accounts above $1M hold none.
The richest accounts give coverage, the small active ones give the map. Seeding
is ordered by account value plus day volume for that reason, and addresses seen
trading live jump the queue.

**What this means.** At this snapshot a material BTC event needs roughly a 2%
fast move; on the small alts nothing was visible at all. Expect the signal to be
silent on most days and to fire in clusters on fast 1.5–3% moves. The first
days of recording replace this single snapshot with a distribution.

---

## 5. What is built

```
trades feed (users) ─┐
leaderboard file ────┼─► LedgerPoller ──► PositionLedger ──► LiqMap.decide() ──► combiner (paper trades)
clearinghouseState ──┘   budgeted REST     levels, fuel,      exhaustion /   └─► LiqMapShadow (evidence)
                         2.5 req/s         crossings          ignition           events + markouts + snapshots
```

| file | role |
|---|---|
| `src/data/position_ledger.py` | pure: parse account state, effective liquidation level per position, fuel within 25/50/100/200/500 bps, crossings (pending → confirmed / refuted by re-poll), OI coverage |
| `src/data/ledger_poller.py` | I/O: address discovery, refresh interval by distance to level (15 s inside 0.5% … 6 h beyond 10%), HTTP 429 backoff, warm-start state file |
| `src/signals/liq_map.py` | `decide(row, params)` pure function + live state machine (cooldown, hold) |
| `src/strategy/liqmap_shadow.py` | one virtual trade per event, signed markouts at 1/5/15/30/60 min, feature snapshot every 30 s |
| `src/backtest/liqmap_study.py` | evidence report + replay of `decide()` over recorded snapshots + control + kill-criteria verdict |
| `scripts/ledger_probe.py` | one-shot map printout |
| `tests/test_liq_map.py` | 37 tests, stdlib `unittest` |

**Exhaustion (traded).** For the swept side, all of:

| condition | default | key |
|---|---|---|
| burnt in the last 300 s ≥ max($50k, 15% of median 5-min volume) | 0.15 | `sweep_min_v5`, `sweep_min_usd` |
| 5-min move toward the swept side ≥ 1.5σ (σ from 5m candles, bipower) | 1.5 | `disp_sigma` |
| no new crossing for 20 s | 20 | `quiet_s` |
| left within 100 bps ≤ 0.5 × burnt, and < 50% of median 5-min volume within 50 bps | 0.5 | `exhaust_ratio` |
| ledger sees ≥ 30% of open interest on that side | 0.30 | `min_coverage` |

Output 0.75…1.0 against the move, held 180 s, one event per symbol and
direction per 15 minutes. Exits are the existing ones: 1.5 × ATR(15m) stop,
trailing stop, time stop 1 h (`stops.time_stop_by_signal.liq_map`).

"Burnt" counts a crossing for 30 s provisionally and afterwards only if a
re-poll showed the position gone or cut by ≥ 10%. A throttled or dead poller
therefore produces silence, not false events.

**Ignition (shadow only).** Crossings in the last 60 s *and* ≥ 50% of a median
5-min volume still within 50 bps: the cascade has fuel. Logged with markouts
in the direction of the move; not traded (`trade_ignition: false`) because a
30 s loop is too slow for it. It also vetoes fades.

**Recorded, not traded.** Each snapshot also stores signed USD exposure by
account size (`net_usd_small/mid/whale`) and USD of positions under water
(`uw_long_usd/uw_short_usd`). Nothing uses them yet. They are there so that a
cohort-positioning study can start from two weeks of data instead of from zero
if the liquidation hypothesis is killed.

---

## 6. Expected edge — priors, and what would replace them

No historical position data exists anywhere (the venue serves current state
only), so nothing below is a backtest.

| quantity | prior | replaced by |
|---|---|---|
| OI coverage on BTC/ETH/SOL/HYPE after the first full sweep | 45–65% (27–38% from 4,000 of 17.5k seeds) | study §1 after 48 h |
| independent event clusters at default thresholds | 2–10 per week, very regime dependent | study §3 after 7 d |
| gross markout of an exhaustion event at 30 min | +10…+25 bps if the thesis holds, ≈ 0 if not | study §2 |
| P(net mean > 0 after 7.3 bps) | ~35% | K3 |
| P(passes every criterion in §7) | ~20–25% | verdict |

Cost model: maker in + taker out = 1.5 + 4.5 + ~1.3 slip = **7.3 bps**; the
paper simulator fills every maker order at last price with no adverse
selection, which flatters a fade entry (a resting bid after a flush fills when
price keeps falling and misses when it bounces). All taker = 4.5 + 4.5 + ~2 =
**11 bps**. Read the report at both (`--cost-bps 11`).

Dollars, if it works at +15 bps net and 5 events a week:

| notional per trade | per trade | per week |
|---|---|---|
| $3 (today's sizing) | $0.0045 | $0.02 |
| $150 (per-position cap, 15% of $1,000) | $0.23 | $1.1 |

Capacity is not the constraint (post-flush top-20 depth is $1M+ on majors).
Account size is.

---

## 7. Kill criteria (fixed before any outcome data; coded in `liqmap_study.py`)

Evaluated on shadow events, primary horizon 30 min, net of 7.3 bps, statistics
clustered in 15-minute buckets (one market-wide flush = one observation).

| # | when | kill if |
|---|---|---|
| K1 coverage | after 48 h | median OI coverage on any of BTC/ETH/SOL/HYPE < 30% |
| K2 frequency | after 7 d | fewer than 1 exhaustion event per day |
| K3 edge, checkpoint 1 | at 40 clusters | net mean < 0 **and** t < −1 |
| K3 edge, checkpoint 2 | at 100 clusters | net mean < +5 bps **or** t < 1.5 |
| K4 vs control | at 40 clusters each | exhaustion beats the ledger-blind fade by < 5 bps |
| K5 information | at 30 clusters per bucket | fades after burnt > 5% of volume beat fades after burnt = 0 by < 5 bps |

K5 uses every displacement (hundreds a day) sorted by what the ledger said at
that moment, so it matures weeks before K3 and is the earliest real read.

Operational stops, same day: repeated `[ledger] HTTP 429` at 2.5 req/s (lower
`rate_per_s`; if still throttled at 1.0 the approach does not fit this IP);
refuted crossings above half of all resolved crossings (the level model is
wrong, burnt is not trustworthy).

Any KILL → `signals.enabled.liq_map: false`. Thresholds are not to be retuned
on the data that killed them; `--set key=value` in the study is for what-ifs
and prints that its verdict is not binding.

Timeline: K1 in 2 days, K2 and a first K5 read in 1–2 weeks, K3 checkpoint 1 in
roughly 4–10 weeks at the expected event rate.

---

## 8. Is it retail-impossible?

No, and it should not be sold as that. It is retail-*absent*:

- It exists on one venue. Off-the-shelf bots (grid, DCA, TA, copy-trade) consume
  candles and order books and are written for venues where this data is private.
- It needs a crawler with a rate budget and a priority scheduler, a
  re-implementation of the venue's liquidation math, and the two corrections
  in §4. A map built from raw `liquidationPx` is wrong for most large accounts.
- The traded variable is not the map (analytics sites draw those) but
  burnt-versus-left around a displacement, confirmed by re-polling.

Professional desks on this venue have this data. The bet is that the
conditional fade is too small and too infrequent for them to arbitrage away
completely, not that nobody knows.

---

## 9. Risks

1. **Blind spots.** Positions opened before start by addresses outside the
   leaderboard are invisible until they trade. Far accounts are refreshed every
   6 h unless they trade. Coverage is measured, and the signal is gated on it.
2. **Level error.** Hidden collateral and the fixed co-movement beta make the
   effective level approximate for multi-leg accounts; margin top-ups move it.
   Measured by the refute rate in the status line.
3. **Catching a knife.** A fade into a cascade that resumes. Mitigations: the
   quiet period, the fuel-left veto, ATR stop, 1 h time stop. An ignition event
   after entry cancels the signal but does not close an open position.
4. **Regime.** After a long sell-off nearby levels are gone (today's case); in
   quiet markets nothing crosses. Weeks without an event are possible.
5. **Latency and fills.** Events are acted on within ~5 s; the paper simulator's
   maker fills are optimistic. The report's "late-entry" column shows what
   remains when entering 60 s late.
6. **Combiner interference.** The paper trader blends all signals and holds one
   position per symbol; another signal can block or flip a `liq_map` entry.
   Paper PnL is not the evidence for this signal — the shadow book is.
7. **Dependencies.** The leaderboard file is undocumented (if it goes, discovery
   continues from the trade feed, slower). The REST budget is per IP and shared
   with the trader's boot prefetch and anything else on the host.
8. **Storage.** Snapshots add ~8 MB/day to the trader DB (21-day retention,
   `snapshot_retention_days`).

---

## 10. Trade-offs made

- **Through the combiner, not a standalone book.** Simpler and uses existing
  risk gates and exits; costs clean PnL attribution. The shadow book makes up
  for it. A standalone book is the next step only if K3 passes.
- **Thresholds are reasoned, not fitted.** There was no data to fit on. They may
  be badly placed; K5 and the replay show that without touching the live config.
- **8 symbols.** The ledger already sees every coin each account holds; only
  these 8 have price feeds. More symbols means more events and is the first
  lever if K2 fails, at the cost of three WebSocket connections per symbol.
- **One evaluation lock per symbol** was added in `src/main.py`: the event
  trigger calls `evaluate_symbol` out of cycle, and without the lock it could
  interleave with the 30 s and 5 s tasks and open or close a position twice.

---

## 11. Run instructions (VPS)

```bash
cd ~/perp_lab

# 0. sanity: scripts/dump.sh leaves the checkout on data-dumps, and the web
#    config editor rewrites config/scalp.yaml in place
git branch --show-current          # must print: main   (else: git checkout main)
git status --short                 # if config/scalp.yaml is modified: git stash

# 1. code
git pull --ff-only origin main
git log -3 --oneline

# 2. tests inside the image (37 tests, ~1 s)
docker compose build trader
docker compose run --rm --no-deps -v "$PWD/tests:/app/tests" trader \
    python -m unittest tests.test_liq_map

# 3. restart the trader only (collector keeps recording)
docker compose up -d --no-deps trader

# 4. watch
docker compose logs -f trader | grep -E "\[ledger\]|\[liqmap\]"
```

What the log must show:

| when | line | if not |
|---|---|---|
| right after warmup | `[ledger] poller started: rate=2.5/s (~300 weight/min of 1200)` | `liq_map.enabled` is false or old image |
| +10 s | `[ledger] leaderboard seed: ~17500 accounts … unpolled queue=…` | `leaderboard seed failed` → runs on trade-feed discovery only, coverage builds over days instead of hours |
| every 5 min | `[ledger] polls/min=150 (weight 300/1200) accounts=… unpolled=… 429=0 … OI coverage L/S BTC:27%/35% …` | `429` growing → set `liq_map.rate_per_s: 1.5` |
| on an event | `[liqmap] EVENT #1 BTC exhaustion LONG px0=… burnt=$… left=$…` | none for days is expected in quiet markets |

`unpolled` falls to ~0 in 2–5 hours; coverage should then sit above 30% on the
majors. State survives restarts (`db/ledger_state.json` in the `trader_db`
volume).

```bash
# map and status as JSON
curl -s localhost:8787/api/liqmap | python3 -m json.tool | head -60

# the evidence report — run after 48 h, 7 d, then weekly
docker compose exec trader python -m src.backtest.liqmap_study --db db/perp_lab_scalp.db
docker compose exec trader python -m src.backtest.liqmap_study --db db/perp_lab_scalp.db --cost-bps 11

# what-if on recorded data (does not change the live config; verdict not binding)
docker compose exec trader python -m src.backtest.liqmap_study --db db/perp_lab_scalp.db \
    --set sweep_min_v5=0.05 --set disp_sigma=2.0

# optional: print the current map from a cold start, ~12 min at 2/s
docker compose exec trader python -m scripts.ledger_probe --top 1500 --rate 2
```

Switches (`config/scalp.yaml`; the `signals` ones hot-reload from the web UI):

| goal | setting |
|---|---|
| keep recording, stop paper-trading it | `signals.weights.liq_map: 0.0` |
| stop everything (poller included) | `liq_map.enabled: false`, restart trader |
| lower REST use | `liq_map.rate_per_s` (restart) |
