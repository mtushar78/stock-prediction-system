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
`.env`). The radar is rescanned after every 8-minute scrape (10:00–14:00).

| Email | When |
|---|---|
| Morning brief | first scan ≥ 10:30 — light + the whole buy list |
| New buys | names not yet emailed join the list, clear the bar by 2 points, and hold for 2 scans; ≥ 30 min apart |
| Light change | the light flips and holds for 2 scans |
| Closing call | first scan ≥ 13:30 — **the list to act on** |
| After close | only if the 14:05 final prices add a new name |
| 🚨 Reversal signal | **immediately** when the dashboard reversal signal fires — once per stock per day |

State is in SQLite (`radar_state`, `radar_alert_log`, `radar_picks_log`), so a
restart never double-sends. Final buy lists are logged daily; the page shows
how past lists are doing.

## 5. Files

| File | Role |
|---|---|
| `src/opp_features.py` | features + market light (train = serve) |
| `src/opp_model.py` | numpy tree scorer + per-stock reasons |
| `src/opportunity_engine.py` | live scan (one bulk read, cached history) |
| `src/radar_notifier.py` | emails + state + picks log |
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
