# STRATEGY V3 — what $1,000 can honestly earn here

Written 2026-12-04. Follows `STRATEGY_V2.md` (liq_map, still running).
Every number is measured on this venue's own data; sources and commands are
given so each one can be re-run. Priors are labelled as priors.

---

## 0. The answer

**10% a week, sustained, is not available — not at this scale, not at any.**
§1 shows why in two lines of arithmetic.

**What the data supports is roughly 0.3–0.7% a week on average** (about
$3–7 a week on $1,000), from one rule that survived testing: follow the
one-month trend on the liquid coins, every coin sized to the same risk. It is
not stable. The median week is about zero, half of all weeks lose, and the
account has to sit through a drawdown of a third of its value.

Everything else that was tested — the scalp signals, a blind fade,
cross-sectional carry, momentum and reversal — is zero or negative after costs.

| | weekly, compounded | basis |
|---|---|---|
| asked for | +10% | — |
| best case measured (trend book, 2021–2026) | +0.69% | backtest, Sharpe 1.16 ± 0.53 |
| same rule, 2024–2026 only | +0.33% | backtest, Sharpe ≈ 0.65 |
| scalp book as it runs today | −9 bps per trade | 37 live paper trades |
| liq_map | unknown, 0 events so far | §3 |

The trend book is built and runs in paper next to everything else (§5).

---

## 1. Why not 10% a week

**Growth has a ceiling set by the Sharpe ratio.** For a strategy with annual
Sharpe ratio S, the fastest it can compound — at any leverage — is S²/2 per
year in log terms, and it gets there by running at a volatility equal to S.
Ten percent a week is 52 × ln(1.1) = 4.96 per year (×142). That needs
S ≥ 3.15, run at 315% annual volatility. At half that leverage, which is where
accounts survive, S ≥ 3.6.

| Sharpe | best possible growth | at volatility | what has it |
|---|---|---|---|
| 0 | none | — | the scalp book today |
| 0.65 | +23%/y (0.4%/wk) | 65% | trend rule, 2024–2026 |
| 1.16 | +96%/y (1.3%/wk) | 116%; losing half the account is a coin flip | trend rule, full sample, at ruinous leverage |
| 3.15 | +14,100%/y (10%/wk) | 315% | co-located market makers; nothing reachable from one VPS at taker fees |

**The same thing counted in trades.** $100 a week = trades × notional × net
edge. With all of the equity in every trade ($1,000) and a net edge of +5 bps
after costs — better than anything measured here — that is 200 round trips a
week. The measured net edge of the scalp book is −9 bps.

A track record of 10% weeks exists only as a short run of leveraged variance.
At slot_vol 1.0 the trend book below had a +10% week 15% of the time and a
−10% week 7% of the time.

---

## 2. What was tested

All on this venue's history. Each rule was written down first and run with one
setting; the table reports every one, including the failures. "±" is the
standard error of the Sharpe ratio (≈ 1/√years) — read it before the estimate.

| candidate | data | result after costs | verdict |
|---|---|---|---|
| scalp signals, as deployed | 37 closed paper trades | gross −3 bps, fees 5.9 bps per trade | no edge |
| blind fade of 1.5σ 5-minute moves | 22.7 h of ticks, n = 440 | −2.2 bps gross at 30 min | no edge |
| liq_map (V2) | live since deploy | 0 events; see §3 | unproven, slow |
| cross-sectional reversal, 1 day | 2.9 y, top 40 by volume | −46%/y daily, −17%/y weekly | dead |
| cross-sectional carry, 3-day funding | 0.65 y, 71 coins | funding +6%/y, price −5%/y, costs −5%/y → −4%/y, Sharpe −0.25 ± 1.26 | not there |
| cross-sectional momentum, 21 days | 2.9 y, top 40 | +16%/y per unit gross, Sharpe 0.67 ± 0.65; 2026 negative | weak; needs 40 positions, not workable at $1,000 with a $10 minimum order |
| carry + momentum | 0.65 y | +4.5%/y, Sharpe 0.28 ± 1.26 | noise |
| **trend, 28 days, liquid coins** | **5.9 y** | **+42%/y at 36% vol, Sharpe 1.16 ± 0.53, positive every year** | **the one survivor** |

How the cross-sectional tests were kept honest: the universe is chosen
point-in-time (30-day median volume ≥ $2M, top 40), delisted coins are in the
data (17 of them were in the universe at some point), every weight change pays
the taker fee plus a spread by liquidity tier, funding is charged from the
venue's hourly record, and each book is also run with every decision delayed a
day.

A warning that came free with the work: with funding for only the first 25 of
71 coins downloaded, carry + momentum showed a Sharpe of 1.56. With all 71 it
is 0.28. Nothing about the rule changed.

Reproduce:

```bash
python -m scripts.fetch_xs_history candles                       # ~12 min
python -m scripts.fetch_xs_history funding --days 240 --top 40   # ~37 min
python -m scripts.fetch_xs_history funding --days 1320 --coins BTC,ETH,SOL,HYPE
python -m src.backtest.xs_backtest --from 2024-01-01
python -m src.backtest.trend_backtest --coins BTC,ETH,SOL,HYPE,DOGE,AVAX,LINK,SUI
```

---

## 3. liq_map: one more measurement, and it lowers the odds

V2 named "more symbols" as the first lever if events turned out too rare. The
4,000 crawled accounts hold positions in every coin, so this could be checked
without building anything: USD within 5% of a liquidation level, per coin.

| | coins | USD within 2% of a level | USD within 5% | coins with ≥ $50k within 5% |
|---|---|---|---|---|
| BTC, ETH, SOL, HYPE | 4 | $10.4M | $57.7M | 4 |
| every other listed perp | 175 | $0.02M | $2.4M | 7 |

The reason is structural: BTC and ETH allow 25–40× leverage, most other coins
3–10×, which puts a new position's level 10–30% away. Adding coins would add
almost no events. liq_map stays what V2 said it is — a signal that fires on
fast 2% moves in the majors — and its frequency criterion (K2) is now more
likely to fail than to pass. It keeps recording; nothing about it was changed.

---

## 4. The trend book

**Rule** (`src/strategy/trend_core.py`, one setting, not fitted):

```
direction = sign(close / close 28 days ago − 1)
size      = min(slot_vol / 30-day realised vol, 1.5) / number of coins
```

Once a day, after the venue's daily bar closes. A position is traded only when
its direction flips or its target has moved more than 25% away from what is
held. Coins: the eight already configured.

**Backtest**, 2021-01 → 2026-12, costs 5 bps one-way, funding from the venue's
record where it exists (majors from 2023-06) and 11% APR assumed before:

| slot_vol | volatility | Sharpe ± SE | growth 2021–26 | growth 2024–26 | per week, compounded (full / recent) | worst drawdown | worst week | leverage used (median / max) |
|---|---|---|---|---|---|---|---|---|
| 0.25 | 18%/y | 1.18 ± 0.54 | +22%/y | +11%/y | 0.39% / 0.20% | −19% | −6% | 0.33× / 0.79× |
| **0.50** | 36%/y | 1.16 ± 0.53 | +43%/y | +19%/y | **0.69% / 0.33%** | −34% | −12% | 0.66× / 1.29× |
| 1.00 | 67%/y | 1.19 ± 0.54 | +77%/y | +24%/y | 1.10% / 0.41% | −54% | −21% | 1.23× / 1.50× |

Doubling the risk from 0.50 to 1.00 raised 2024–26 growth from 19% to 24% a
year and the drawdown from −34% to −54%. Past 0.50 more risk buys little.

By year at slot_vol 0.50: 2021 +92%, 2022 +20%, 2023 +71%, 2024 +30%,
2025 +17%, 2026 +24%.

What a week looks like on $1,000 at 0.50: mean +$8, **median −$0.2**; one week
in twenty is worse than −$60, one in twenty better than +$109; 50% of weeks are
negative; 6% reach +10%. The money is made in a handful of trend weeks a year.

**How hard it was pushed**

| change | Sharpe |
|---|---|
| as specified | 1.16 |
| every decision one day late | 1.12 |
| costs doubled to 10 bps one-way | 1.10 |
| no band, trade daily | 1.09 |
| only the 3.5 years with recorded funding | 1.07 ± 0.67 |
| BTC, ETH, SOL only | 1.13 (drawdown −45%) |
| always long with the same sizing (no trend rule) | 0.57, drawdown −64% |

Correlation with simply being long: +0.02. It is not leveraged beta.

**What to hold against it**

- t ≈ 2.2, and it is the best of five families tested, so the honest
  significance is weaker than that (roughly 1 in 7 by Bonferroni). The result
  agrees with a large published record on trend in crypto; that prior, not this
  backtest, carries most of the weight.
- Eight coins that move together are closer to two independent bets than to
  eight. A few dozen trend episodes decide the whole result.
- It decays: Sharpe near 2 in 2021 and 2023, 0.5–0.9 since. The planning
  number is the recent one: **+0.3% a week, +0.7% if the older years return.**
- Pre-2023 prices are the venue's backfilled history, not trades on this venue.
- Paper fills at mid with a flat 5 bps. Doubling the cost changes little
  because the book turns over 12% of equity a day.

---

## 5. What is built

| file | role |
|---|---|
| `src/strategy/trend_core.py` | the rule and its simulator (pure) |
| `src/strategy/trend_book.py` | paper book: separate $1,000 virtual account, daily decision, hourly funding and equity snapshot; never touches the scalp book |
| `src/backtest/trend_backtest.py` | the tables in §4 |
| `src/backtest/trend_report.py` | what the paper book did vs what to expect, stop rules, replay check |
| `src/strategy/xs_core.py`, `src/backtest/xs_backtest.py` | cross-sectional books of §2 |
| `scripts/fetch_xs_history.py` | daily candles for all 235 coins ever listed, hourly funding; resumable, paced |
| `tests/test_trend.py`, `test_xs_core.py`, `test_core_fixes.py` | 28 tests (67 with liq_map) |

The paper book and the simulator call the same two functions. Driven day by
day over the same prices they end within $0.01 of each other on a $94 gain
(`test_paper_book_reproduces_the_backtest`). Which daily bar is complete is
read from the venue's bar times, not the host clock.

First local run, 2026-12-04: all eight coins in a 28-day downtrend → eight
shorts, 0.76× gross, $0.38 in fees.

**Four defects fixed on the way** (`tests/test_core_fixes.py`):

| defect | effect | fix |
|---|---|---|
| ctx history kept every event; the feed sends ~1/s, not 1/30 s | 4000 slots = 55–110 min, so the 60-minute OI lookback behind `oi_change` was missing part or all of the time | one point per 15 s, 25 h of history |
| `oi_change` appended to its 24-slot history on every call | "24 h" sigma was the last 6–12 minutes; signal at ±0.9 or more in 70–84% of ticks on random data | sampled every 5 min, 288 slots; now 0% on the same test. Silent for ~3 h after a restart |
| boot prefetch asked for 14 days of 1m candles | venue keeps ~5000; first chunk empty → 0 candles every boot | request only what the buffer holds; 2001 loaded |
| volatility fallback returned an hourly figure | ~8× too large for the first hour after boot | scaled to the 1-minute unit |

The second fix changes how the scalp book trades: `oi_change` stops being a
permanent directional bias. Expect fewer scalp entries.

---

## 6. Stop rules for the trend book

A rule with a Sharpe near 1 cannot be confirmed or refuted in weeks: telling
0.8 from 0 at two standard errors takes about six years. The rules below are
therefore about damage and correctness. `trend_report` evaluates them.

| # | rule | action |
|---|---|---|
| T1 | drawdown from the peak beyond −0.9 × slot_vol (−45% at 0.50) | stop: worse than anything in six years |
| T2 | a full 365 days with a loss | stop: the rule made money in each calendar year 2021–2026 |
| T3 | `--verify`: paper P&L differs from the rule replayed on venue closes by more than 1% + 15% | not a market signal — a bug; fix before reading any result |
| — | live money | not before 8 weeks of paper with T3 passing. Paper adds no statistical evidence here; it proves the plumbing |

---

## 7. Decisions that are the owner's, not the code's

1. **Risk level.** `trend_book.slot_vol`. The table in §4 is the menu: 0.25 is
   a −19% worst case for +0.2–0.4% a week; 0.50 is −34% for +0.3–0.7%.
   Above that the drawdown grows faster than the return.
2. **Capital.** Returns scale with the account, not with effort: the book uses
   under 1.3× leverage on coins that trade billions a day. $1,000 → about $3–7
   a week at 0.50; the same rule on $20,000 → about $60–140.
3. **A higher ceiling exists only outside the current constraints.** The one
   retail-reachable category with a Sharpe above 2 is resting orders on books
   with wide spreads (dozens of coins here quote 10–40 bps wide). It cannot be
   validated on paper — fills, queue position and adverse selection are the
   whole question — so it would mean live orders of $10–20 for a few weeks and
   a different engine. Not started; say so if wanted.
4. **The ML pipeline** needs 3–4 more weeks of ticks before a first honest fit.
   At 7–11 bps round trip it has to find moves the eight tested signals did
   not; the prior is low.

---

## 8. Run instructions (VPS)

```bash
cd ~/perp_lab
git branch --show-current          # must be main (scripts/dump.sh leaves data-dumps)
git status --short                 # stash config/scalp.yaml if the web editor rewrote it
git pull --ff-only origin main
docker compose build trader
docker compose run --rm --no-deps -v "$PWD/tests:/app/tests" trader \
    python -m unittest tests.test_liq_map tests.test_trend tests.test_xs_core tests.test_core_fixes
docker compose up -d --no-deps trader
docker compose logs -f trader | grep -E "\[trend\]|\[ledger\]|\[liqmap\]|WARMUP\] BTC 1m"
```

Expected in the log:

```
[WARMUP] BTC 1m: 2001 candles                                  ← was 0
[trend] paper book on ['BTC', 'ETH', ...]: slot_vol=50% lookback=28d band=25% equity=$1000.00
[trend] day 2026-12-04: equity=$999.62 trades=8 BTC:-0.11 ETH:-0.10 SOL:-0.10 ...
```

One `[trend] day …` line per day, shortly after 00:00 UTC; `trades=0` on most
days is normal.

```bash
curl -s localhost:8787/api/trend | python3 -m json.tool | head -40
docker compose exec trader python -m src.backtest.trend_report --db db/perp_lab_scalp.db
docker compose exec trader python -m src.backtest.trend_report --db db/perp_lab_scalp.db --verify   # weekly

# re-run the research (writes data/xs on the host; ~75 min of downloads at this pace)
docker compose run --rm --no-deps -v "$PWD/data:/app/data" trader sh -c \
  "python -m scripts.fetch_xs_history candles --budget 300 && \
   python -m scripts.fetch_xs_history funding --days 1320 --coins BTC,ETH,SOL,HYPE --budget 300 && \
   python -m src.backtest.trend_backtest --coins BTC,ETH,SOL,HYPE,DOGE,AVAX,LINK,SUI"
```

`--budget 300` keeps the downloads inside the request budget the ledger poller
shares (§11 of V2).

Switches in `config/scalp.yaml`: `trend_book.enabled`, `trend_book.slot_vol`
(restart to apply). The paper account's state is in the trader DB and survives
restarts; changing `slot_vol` takes effect at the next daily decision.
