# Buy Radar

One page (`/radar`) that replaced the **Coiled Springs**, **Rebounds** and
**Momentum** menus (December 2026).

## 1. Why the three menus were merged — the audit

All three answered the same question ("what should I buy?") with three
hand-written scores, each checked with a different yardstick. `audit_three_scanners.py`
runs the three production classifiers point-in-time (only data known that day)
at 372 weekly checkpoints, 2019–2026, and scores every flag with one realistic
trade: **buy next day → T+2 → hold 30 sessions, −15% stop → minus 1% costs.**

| List | Trades | Won | Avg per trade |
|---|---:|---:|---:|
| Any liquid stock (random) | 107,707 | 36% | **−0.9%** |
| Coiled Springs | 3,428 | 37% | **−0.4%** |
| Rebounds | 48,207 | 38% | **−0.6%** |
| Momentum list (Stage 1/2) | 48,179 | 37% | **−0.5%** |
| Momentum ⚡ BUY SETUP | 1,956 | 43% | **+2.2%** |

- The three lists ≈ picking at random. Their scores do not rank winners
  (Spearman: coil +0.05, rebound 0.00, momentum +0.03).
- Only the Momentum ⚡ BUY SETUP had an edge, and it lost in 4 of 8 years
  (2022 −2.9%, 2023 −2.9%, 2024 −6.3%, 2025 −2.0%). With the old tight exit
  (+10% / −7% / 20 days) it was −0.3%.
- On green-light days all three made about +1% — exactly what any stock made
  on those days. The value was in the *day*, not the list.

## 2. What replaced them

Their ideas (tight base, fall-and-turn, trend/breakout) became **inputs** to one
model, with market regime, sector money-flow and DSE circuit behaviour.

- **Features** — `src/opp_features.py`, 76 per stock-day. The same code builds
  the training panel and the live scan (parity-tested: identical model output).
- **Model** — two gradient-boosted tree ensembles trained on 840k stock-days
  (2014–2026): *win* (chance a 30-session trade ends in profit) and *ret* (its
  size). **Score** = average of the two percentile ranks among the day's
  buyable stocks (traded value ≥ 20 lakh/day, price ≥ 5, not locked limit-up).
- **Prod has no ML library**: the trees are exported to
  `src/models/opportunity_model.json` and scored by `src/opp_model.py` (numpy).

### The market light (`opp_features.market_light`)

| Light | Rule | Any stock, 30 sessions |
|---|---|---:|
| 🔴 RED | breadth20 < breadth50 **and** breadth lower than 10 sessions ago | −3.0% |
| 🟡 AMBER | breadth holding, market under its 50-day average, not washed out | −1.2% |
| 🟢 GREEN | breadth holding **and** (market above its 50-day average **or** under 20% of stocks above theirs) | +0.5% |

GREEN ≈ 46% of sessions.

### The buy list (no cap)

**BUY-grade = score in the day's top 10% AND win chance ≥ 50%, on a GREEN day.**
Typically ~13 names (up to 34); on one green day in five, none. Z-category
stocks are never on it (a safety rule — not backtested, category history is
not available). About 130 tickers are Z today, and the backtest could not
exclude them — so the live list can be shorter than the tested one, and the
tested numbers include stocks the live list would skip. The page and the
emails name what was skipped, and warn when most of the list sits in one sector.

### The exit

Hold **30 sessions**, **−15% stop**, **no profit target**. Tight stops and
targets were tested and removed: the same buys with +10% / −7% / 20 days made
+0.3% instead of +3.4%. DSE winners are few and large.

### The sell plan (Dashboard → Current Holdings)

Every holding gets a **target price**, a **stop** and a **hold-until date**
(`src/exit_planner.py`). The rules were chosen in `exit_plan_study.py`: same
buys, ~60 different exits, 2018–2026, after 1% costs. Average per trade:

| Exit | Buy Radar buys | Reversal buys | Any stock |
|---|---|---|---|
| Old portfolio rules (−7% stop, ATR trailing stop, 10-day "zombie") | +0.3% | +2.1% | −0.7% |
| Hold 30 sessions, −15% stop | +3.4% | +1.1% | −1.0% |
| **The sell plan** | **+4.0%** | **+2.5%** | **+0.3%** |

| Rule | What it does | Why |
|---|---|---|
| Hold-until date | 30 sessions after the buy (20 for a reversal buy). On that day: close above the 20-day average, in profit, light not RED → the date moves 5 sessions later (max 60). Otherwise sell. | Extending strong holdings: +3.4% → +3.8%, better in 7 of 9 years. |
| Market exit | 10 RED-light closes in a row → sell next session. | Helped every entry set; on "any stock" it turned −0.8% into +0.4%, 9 of 9 years. 5–8 RED days was too twitchy. |
| Stop | −15% (−10% for a reversal buy, as the reversal emails say). | −10% on Radar buys cost 0.6% per trade; no stop at all was best on paper but is not a risk anyone should carry. |
| Target — trend holdings | 30% above the 20-day average (never under +10% on the buy). Moves daily. After a close above it, sell on the first lower close. | **Every nearer target lost money**: +10% → +1.5%, +20% → +2.8%, +30% → +3.3% vs +3.4% with none. This far one is free (+4.0%). |
| Target — reversal buys | Fixed +25% on the buy price. | Reversals are bounces, not trends: a target helps there (+2.3% → +2.5%). |

How a holding is typed: bought within 7 days after a reversal signal →
reversal plan; a Buy Radar pick or anything else → trend plan.

The plan is **replayed from the buy date on every page load** (prices + the
stored market light in `market_light_log`), so it cannot drift. The first rule
that fires ends the plan, exactly as in the backtest — the live code was
checked against the simulator on 18,600 historical trades with zero differences.
A holding kept past its plan shows **PAST PLAN**: the tested edge is over.

Owners can also set **their own sell date** per holding (🔔). Dashboard banner
+ one email per event: stop hit, target reached / done, hold date (at the
closing-call scan: "sell before the close" or "date moved"), market exit, own date.

## 3. Results (walk-forward, 2018–2026, after 1% costs)

To score year Y the model only sees data up to Y−1, minus a 35-session purge.

| | Trades | Won | Avg | Avg win | Avg loss |
|---|---:|---:|---:|---:|---:|
| Any buyable stock | 486,732 | 36% | −1.2% | +13.5% | −9.3% |
| **Buy list (green days)** | 9,609 | **50.5%** | **+3.4%** | +15.2% | −8.7% |
| — first 5 on the list | 3,042 | 52.9% | +4.3% | | |
| — names 6–15 | 4,242 | 50.3% | +3.5% | | |
| — names 16+ | 2,325 | 48.0% | +1.9% | | |
| Same bars on 🟡 days | 3,739 | 40% | −0.4% | | |
| Same bars on 🔴 days | 7,805 | 37% | −1.2% | | |
| Top 10% but win chance < 50% | 8,444 | 43% | +1.1% | | |

By year: 2018 +4.2 · 2019 +0.8 · 2020 +8.5 · 2021 +3.5 · **2022 −2.0** · 2023 +3.4 ·
2024 +0.3 · 2025 +3.7 · 2026 +5.5.

Portfolio test (equal slots, never re-buying a held name): 5 slots +8.8%/yr,
10 slots +8.7%/yr, 20 slots +9.9%/yr; worst fall −30% to −38%. Every version
lost money in 2018, 2022 and 2024 (5 slots also in 2019 and 2020, 10 slots in
2019); 2021 alone made +38% to +88%.

### Read this before trusting it

- **Half the trades lose.** The edge is winners (+15%) being bigger than losers (−9%).
- **It is a small-stock edge.** Requiring 50 lakh/day cuts it to +2.8%; at
  1 crore/day it is +1.1%. Keep position sizes small next to daily turnover.
- **The light and the two bars were chosen on the same test years** (about 10
  light variants, a 4×6 grid of bars). Neighbouring settings give similar
  numbers, but expect live results to be somewhat lower.
- Per-trade +3.4% does not turn into +3.4% × many trades: picks overlap and
  cluster, hence ~+9%/yr in the portfolio test, with −30% drawdowns.

## 4. Emails (`src/radar_notifier.py`)

Sent through Resend (`RESEND_API_KEY`, `RADAR_EMAIL_TO`, optional `APP_URL` in
`.env`). The radar is rescanned after every 8-minute scrape while the market
is open.

**Hours come from DSE, not from the code.** `src/market_clock.py` reads the
session block of DSE's live feed (open, close, end of the closing-price
session, trading day or not). Since 7 Dec 2026 DSE trades 10:00–14:20 with a
closing-price session to 14:30. The **closing call** is the first scan in the
last 32 minutes (13:48, shown as "1:50 PM"); final prices are stored at the
first scan after the closing-price session (14:32) and confirmed ~40 minutes
later. Nothing runs on a closed day. If DSE moves the hours again, everything
follows by itself.

| Email | When |
|---|---|
| Morning brief | first scan ≥ 10:30 — light + the whole buy list |
| New buys | names not yet emailed join the list, clear the bar by 2 points, and hold for 2 scans; ≥ 30 min apart |
| Light change | the light flips and holds for 2 scans |
| Closing call | first scan in the last 32 minutes (13:48 now) — **the list to act on** |
| After close | only if the final prices (14:32) add a new name |
| 🚨 Reversal signal | **immediately** when the dashboard reversal signal fires — once per stock per day |
| 🔴 Sell plan | a holding's stop / target / hold date / market exit fires, or the owner's own sell date arrives — once per event, to that holding's owner |

State is in SQLite (`radar_state`, `radar_alert_log`, `radar_picks_log`), so a
restart never double-sends. Final buy lists are logged daily; the page shows
how past lists are doing.

## 5. Robot Trader (`/robot`, `src/paper_robot.py`)

A paper account — 20,000 Tk of pretend money, real prices — that follows the
rules above with nobody touching it. It is a live forward test of the app's
own advice, and a way to watch the rules being applied.

| | Rule |
|---|---|
| When | Once a market day, at the closing call (13:48 now; follows DSE's hours). |
| Buy | GREEN days only, from the buy list, best first. 10 equal slots (1/10 of the account's worth each). Never re-buys a held name. |
| Sell | The sell plan above, replayed for each holding. Stops are checked on every scan; a plan that ended at yesterday's close is sold at the first scan of the next session. |
| T+2 | A buy on day D can be sold from D+2. |
| Costs | 0.5% each way (0.4% commission + 0.1% slippage) = the backtest's 1% round trip. |
| Fills | The last traded price at the scan. No fill if the stock has not traded today or sits on its lower price limit. |

Two rules are the robot's own housekeeping and are **not backtested**: at most
3 new buys a day (spreads entry dates) and at most 3 holdings per sector.

Tables: `robot_account`, `robot_positions` (one row per round trip),
`robot_days` (daily worth + the day's flags), `robot_log` (the diary). The robot
runs inside `_radar_after_scrape`; `/api/robot` only reads. Every write is
guarded, so a restart or a repeated scan cannot trade twice.

## 6. Scrip Netting desk (`/netting`, `src/day_trader.py`)

DSE plans same-day buy and sell ("scrip netting") from 17 Dec 2026 for 28 of
the DS30 stocks (POWERGRID and LANKABAFIN are left out). The page shows only
those 28, live, and two paper robots that day-trade them.

**How it watches.** Not a cron. One asyncio task (`_price_watcher` in
`backend/main.py`) asks DSE's live feed every 30 seconds while the market is
open and sleeps otherwise. It is plain Python — no pandas, no model: 28
stocks in memory, 1-minute bars saved to `day_bars`, 5-minute bars in memory
for EMA 9 / EMA 21 / RSI 14. One tick costs a 20 KB download and a few
milliseconds. `/api/netting` only reads, and the payload is cached per tick.

| Robot | Buys | Sells |
|---|---|---|
| 🧲 Dip buyer (`DIP`) | a stock 4% or more below yesterday's close, 10:05–13:50 | in the last 6 minutes of trading; no target, no stop |
| 📈 Trend rider (`TREND`) | EMA 9 crosses above EMA 21 on 5-minute bars, RSI 50–75, volume 1.5× usual, price above the day's average, stock usually moves ≥ 2% a day; 10:20–13:35; at most 3 a day | +3% target, −1.5% stop, or EMA 9 back under EMA 21; else in the last 6 minutes |

Both: 20,000 Tk of pretend money, 4 equal slots, 0.5% each way, one trade per
stock per day, fills at the last traded price seen, never short. A position
that cannot be sold (stock locked at its lower limit) is sold after
settlement, two sessions later. Trades before 17 Dec are marked practice.

**Honest status: no tested edge.** `netting_study.py` (daily bars, 28 stocks,
2018→Dec 2026, 1% round trip): the median day range is ~2%; buying a 4% dip
and selling at the close lost 0.35% a trade (34% won); buying a stock already
up 2% lost 1.5% (20% won); even buying the exact low and selling the exact
high made only +1.4%. No filter or year turned it positive. The robots are an
experiment and the page says so. The Trend rider's rule comes from a video
and has **never** been backtested — there was no intraday history. `day_bars`
now collects it; test the rules on it once a few weeks exist.

Tables: `day_bars`, `day_account`, `day_trades`, `day_days`, `day_log`.
To revisit: the list of 28 can change; T+1 settlement is planned for
4 Jan 2027 (the "sold after 2 sessions" rule then becomes 1).

## 7. Files

| File | Role |
|---|---|
| `src/opp_features.py` | features + market light (train = serve) |
| `src/opp_model.py` | numpy tree scorer + per-stock reasons |
| `src/opportunity_engine.py` | live scan (one bulk read, cached history) |
| `src/radar_notifier.py` | emails + state + picks log |
| `src/exit_planner.py` | sell plan per holding (target, stop, hold-until date, own date) + its emails |
| `exit_plan_study.py` | the exit backtest behind the sell plan (research venv) |
| `src/paper_robot.py` | the Robot Trader: paper account that follows the buy list + sell plan |
| `frontend/app/robot/page.tsx` | the Robot Trader page |
| `src/market_clock.py` | DSE's session clock, read from the live feed (hours, trading day, closing call) |
| `src/day_trader.py` | Scrip Netting desk: price watcher state, 1-minute bars, the two day-trade robots |
| `frontend/app/netting/page.tsx` | the Scrip Netting page |
| `netting_study.py` | the same-day-trading study behind the page's warning box |
| `src/models/opportunity_model.json` | exported model + its track record |
| `backend/main.py` | `/api/radar`, `/api/radar/email-now`, scheduler hook |
| `frontend/app/radar/page.tsx` | the page |
| `opp_research.py`, `train_opportunity_model.py`, `audit_three_scanners.py` | research (need `lightgbm`; not used on prod) |

Retrain (research machine, in a virtualenv with `lightgbm`):

```
python _sync_gap.py
python opp_research.py                  # rebuild the panel
python train_opportunity_model.py all   # walk-forward + report + export JSON
```
