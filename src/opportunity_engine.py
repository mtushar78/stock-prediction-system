"""Buy Radar engine — ONE ranked list that replaces Coiled Springs, Rebounds
and Momentum.

Why one list: the three old menus answered the same question ("what should I
buy?") with three hand-written scores built from three different sources. The
point-in-time audit (audit_three_scanners.py) showed that under one realistic
trade none of them beat buying a random liquid stock, and none of their scores
ranked outcomes. This engine keeps their IDEAS as inputs (coil tightness,
rebound geometry, trend/breakout structure) and lets a model trained on 840k
DSE stock-days decide how much each one is worth in the current market
(train_opportunity_model.py, docs/BUY_RADAR.md).

What a scan produces:
  * the MARKET LIGHT  — GREEN (buy) / AMBER (careful) / RED (no new buys)
  * a SCORE 0-100 for every buyable stock (its rank in today's market)
  * the BUY LIST — every stock that is buy-grade today, however many that is
    (score in the top 10% AND model win chance >= 50%; none on a weak day)
  * for each: a plain-English why, a setup tag (Coil / Rebound / Momentum),
    a -15% disaster stop and a hold-until date

Efficiency (the old pages each re-read up to 9 years of bars per request):
  * ONE bulk read of ~2.5 years, shared by everything
  * history before today is cached in memory; an intraday rescan only re-reads
    today's ~400 rows
  * the caller caches the finished result on the data fingerprint

Train/serve consistency: every number the model sees comes from
src/opp_features.py — the same functions that built the training panel.
"""
from __future__ import annotations

import logging
import math
import threading
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytz
from sqlalchemy import text

from src.opp_features import (FEATURES, WASHOUT_BREADTH, add_context, adjust_ohlc, clean_ohlc,
                              market_light, ticker_features)
from src.opp_model import OppModel
from src import market_clock

logger = logging.getLogger(__name__)

BD_TZ = pytz.timezone('Asia/Dhaka')

# ---- data window -------------------------------------------------------- #
HISTORY_CAL_DAYS = 950        # ~620 sessions: covers the 420-bar average + context
MIN_BARS = 260                # same floor the training panel used
CTX_DATES = 80                # sessions of cross-section kept for market/sector context

# ---- who is buyable ------------------------------------------------------ #
MIN_PRICE = 5.0
MIN_BUY_TURNOVER = 2_000_000  # BDT/day (20 lakh) — enough traded value to get filled

# ---- buy-grade bars (validated in train_opportunity_model.py; no cap on count) ----
#   rank bar : score in the day's top 10%          -> "one of today's best"
#   level bar: model win probability >= 50%        -> "and today is worth buying"
# Top-decile names that FAIL the level bar made +1.1% per trade (and -10% in
# 2024); names that pass both made +3.4%. The exported model carries the exact
# values its track record was measured with; these are only fallbacks.
BUY_MIN_SCORE = 90.0
BUY_MIN_PWIN = 0.50
STRONGEST_N = 5               # the first few on the list tested best (+4.3% vs +3.4%)

# ---- the trade plan (validated exit: see opp_research.py) ---------------- #
HOLD_SESSIONS = 30
STOP_PCT = 15.0

# ---- DSE session: hours come from src/market_clock.py (10:00 -> 14:20 since
# 7 Dec 2026; they change a few times a year) ------------------------------- #
def _session(now: datetime) -> tuple:
    """(minutes since the open, session length in minutes)."""
    s = market_clock.session(now)
    return now.hour * 60 + now.minute - s['open'], max(s['close'] - s['open'], 90)

_model_lock = threading.Lock()
_model: OppModel | None = None


def get_model() -> OppModel:
    global _model
    with _model_lock:
        if _model is None:
            _model = OppModel.load()
        return _model


# ------------------------------------------------------------------------- #
# Session clock + intraday volume projection
# ------------------------------------------------------------------------- #
def session_fraction(now: datetime | None = None) -> float:
    """Share of a normal day's VOLUME that has usually traded by `now`.

    DSE volume is U-shaped: heavy first 30 minutes (~25%), slow middle (~50%),
    heavy last 40 minutes (~25%). Used to scale today's
    partial volume up to a full-day estimate so intraday volume features mean
    the same thing they meant in training (which used full days).
    """
    now = now or datetime.now(BD_TZ)
    m, length = _session(now)
    if m <= 0:
        return 0.0
    if m >= length:
        return 1.0
    if m <= 30:
        f = 0.25 * m / 30.0
    elif m <= length - 40:
        f = 0.25 + 0.50 * (m - 30) / (length - 70.0)
    else:
        f = 0.75 + 0.25 * (m - (length - 40)) / 40.0
    return float(min(1.0, max(f, 0.0)))


def session_progress(now: datetime | None = None) -> float:
    """Share of the session's TIME elapsed (0 before the open, 1 after the close)."""
    now = now or datetime.now(BD_TZ)
    m, length = _session(now)
    return float(min(1.0, max(0.0, m / length)))


# ------------------------------------------------------------------------- #
# History cache: bars before the latest day never change intraday
# ------------------------------------------------------------------------- #
class _History:
    def __init__(self):
        self.key = None
        self.base: dict = {}          # ticker -> dict(date, o, h, l, c, v) numpy arrays
        self.lock = threading.Lock()

    def load(self, engine, as_of: str):
        cutoff = (datetime.strptime(as_of, '%Y-%m-%d')
                  - timedelta(days=HISTORY_CAL_DAYS)).strftime('%Y-%m-%d')
        n = pd.read_sql_query(
            text("SELECT COUNT(*) AS n FROM stock_data WHERE date >= :c AND date < :d AND close > 0"),
            engine, params={'c': cutoff, 'd': as_of})['n'].iloc[0]
        key = (as_of, cutoff, int(n))
        with self.lock:
            if key == self.key:
                return self.base
            df = pd.read_sql_query(
                text("SELECT ticker, date, open, high, low, close, volume FROM stock_data "
                     "WHERE date >= :c AND date < :d AND close > 0 ORDER BY ticker, date"),
                engine, params={'c': cutoff, 'd': as_of})
            for col in ('open', 'high', 'low', 'close', 'volume'):
                df[col] = pd.to_numeric(df[col], errors='coerce')
            df = df.dropna(subset=['close'])
            df['volume'] = df['volume'].fillna(0.0)
            df['date'] = df['date'].astype(str).str[:10]
            base = {}
            for tk, g in df.groupby('ticker', sort=False):
                base[str(tk)] = {
                    'date': g['date'].to_numpy(),
                    'o': g['open'].to_numpy(dtype=float), 'h': g['high'].to_numpy(dtype=float),
                    'l': g['low'].to_numpy(dtype=float), 'c': g['close'].to_numpy(dtype=float),
                    'v': g['volume'].to_numpy(dtype=float),
                }
            self.base, self.key = base, key
            logger.info(f"radar: history cache loaded ({len(base)} tickers, {len(df):,} bars, "
                        f"{cutoff} .. <{as_of})")
            return self.base


_history = _History()


def _latest_rows(engine, as_of: str) -> pd.DataFrame:
    df = pd.read_sql_query(
        text("SELECT ticker, open, high, low, close, volume, is_final FROM stock_data "
             "WHERE date = :d AND close > 0"), engine, params={'d': as_of})
    for col in ('open', 'high', 'low', 'close', 'volume'):
        df[col] = pd.to_numeric(df[col], errors='coerce')
    df['volume'] = df['volume'].fillna(0.0)
    return df.dropna(subset=['close'])


# ------------------------------------------------------------------------- #
# Feature frame for one as-of date
# ------------------------------------------------------------------------- #
_KEEP_ARRAYS = ('close_raw', 'sma20', 'sma50', 'sma200', 'hi20_prev', 'lo20', 'hi252',
                'lo252', 'atr', 'volume', 'turn', 'turn20', 'above20', 'above50', 'above200')


def build_frame(engine, as_of: str | None = None, vol_scale: float = 1.0,
                ctx_dates: int = CTX_DATES):
    """(context frame for the last `ctx_dates` sessions, per-ticker extras, as_of).

    `vol_scale` (>1 intraday) multiplies today's partial volume up to a full-day
    estimate. Pass `as_of` to replay a past date (parity tests). `ctx_dates` is
    only raised by light_history(), which needs a longer run of market days.
    """
    if as_of is None:
        as_of = str(pd.read_sql_query(text("SELECT MAX(date) AS d FROM stock_data"),
                                      engine)['d'].iloc[0])[:10]
    base = _history.load(engine, as_of)
    latest = _latest_rows(engine, as_of)
    latest_map = {str(r.ticker): r for r in latest.itertuples(index=False)}
    is_final = bool(len(latest) and (latest['is_final'].fillna(1) >= 1).all())

    try:
        sdf = pd.read_sql_query(text("SELECT ticker, sector, market_category FROM fundamentals"), engine)
        sector_map = {str(t): (s if isinstance(s, str) and s.strip() else None)
                      for t, s in zip(sdf['ticker'], sdf['sector'])}
        cat_map = {str(t): (c.strip().upper() if isinstance(c, str) else None)
                   for t, c in zip(sdf['ticker'], sdf['market_category'])}
    except Exception:
        sector_map, cat_map = {}, {}

    frames, extras = [], {}
    for tk, b in base.items():
        r = latest_map.get(tk)
        if r is None:
            # No bar today: not scoreable today, but its recent days still count
            # toward market breadth / sector flow exactly as they did in training.
            dates, o, h, l, c, v = b['date'], b['o'], b['h'], b['l'], b['c'], b['v']
        else:
            dates = np.append(b['date'], as_of)
            o = np.append(b['o'], r.open)
            h = np.append(b['h'], r.high)
            l = np.append(b['l'], r.low)
            c = np.append(b['c'], r.close)
            v = np.append(b['v'], float(r.volume) * vol_scale)
        if len(c) < MIN_BARS:
            continue
        o, h, l, c = clean_ohlc(o, h, l, c)
        c_raw = c.copy()
        o, h, l, c, _f, gaps = adjust_ohlc(o, h, l, c)
        F = ticker_features(o, h, l, c, v, c_raw=c_raw)
        k = min(ctx_dates, len(c))
        fr = pd.DataFrame({name: np.asarray(arr[-k:], dtype=float) for name, arr in F.items()})
        fr.insert(0, 'ticker', tk)
        fr.insert(1, 'date', dates[-k:])
        fr['sector'] = sector_map.get(tk)
        frames.append(fr)
        if r is None:
            continue
        extras[tk] = {
            'spark': c[-60:],
            'day_low': float(l[-1]), 'day_high': float(h[-1]),
            'vol_today': float(r.volume),
            'recent_action': bool(len(gaps) and gaps[-1] >= len(c) - 60),
            'category': cat_map.get(tk),
        }
    if not frames:
        return None, {}, as_of, is_final
    df = pd.concat(frames, ignore_index=True)
    df = add_context(df)
    return df, extras, as_of, is_final


def light_history(engine, sessions: int = 200, as_of: str | None = None) -> tuple:
    """([{date, state}] oldest first, as_of, is_final) — the market light for the
    last `sessions` trading days, from the same code the live scan uses.

    The scan itself only keeps ~30 days (its 80-day frame, minus the 50 days the
    index average needs). The sell plan (src/exit_planner.py) needs more: the
    light on every hold-until date of the last 60 sessions, and how many RED
    days in a row. Heavy (a full feature pass) — callers store the result.
    """
    warm = 55                                  # 50-day index average + 10-day breadth change
    df, _extras, as_of, is_final = build_frame(engine, as_of=as_of, ctx_dates=sessions + warm)
    if df is None:
        return [], as_of, is_final
    hist = (df.groupby('date', sort=True)
              .agg(b20=('breadth20', 'first'), b50=('breadth50', 'first'),
                   chg=('breadth_chg10', 'first'), idx=('idx_d50', 'first')).tail(sessions))
    out = [{'date': str(d), 'state': str(market_light(r.b20, r.b50, r.chg, r.idx))}
           for d, r in hist.iterrows() if not (math.isnan(r.chg) or math.isnan(r.idx))]
    return out, as_of, is_final


# ------------------------------------------------------------------------- #
# Plain-English reasons (from the model's own per-feature contributions)
# ------------------------------------------------------------------------- #
def _pct(x, d=0):
    return f"{x * 100:+.{d}f}%"


def _phrase(f: str, v: float, row: dict) -> str | None:
    """A short, neutral, TRUE statement about feature `f` at value `v`."""
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    if f in ('d_sma20',):
        return f"{abs(v) * 100:.0f}% {'above' if v >= 0 else 'below'} its 20-day average"
    if f in ('d_sma50',):
        return f"{abs(v) * 100:.0f}% {'above' if v >= 0 else 'below'} its 50-day average"
    if f in ('d_sma200', 'd_sma420'):
        return f"{abs(v) * 100:.0f}% {'above' if v >= 0 else 'below'} its long-term average"
    if f in ('sl_sma20', 'sl_sma50'):
        return f"Short-term trend {'turning up' if v >= 0 else 'still pointing down'}"
    if f == 'sl_sma200':
        return f"Long-term trend {'rising' if v >= 0 else 'falling'}"
    if f == 'stack':
        return {4: "All averages lined up bullishly", 3: "Averages mostly lined up bullishly",
                0: "Averages lined up bearishly"}.get(int(round(v)), "Averages mixed")
    if f in ('ret1',):
        return f"{_pct(v, 1)} today"
    if f in ('ret2', 'ret5'):
        return f"{_pct(v)} this week"
    if f in ('ret10', 'ret20', 'rs20', 'rk_ret20', 'rk_ret5'):
        r = row.get('ret20')
        if r is None or math.isnan(r):
            return None
        return (f"Down {abs(r) * 100:.0f}% this month" if r <= -0.03
                else f"Up {r * 100:.0f}% this month" if r >= 0.03 else "Flat this month")
    if f in ('ret60', 'rs60', 'rk_ret60'):
        r = row.get('ret60')
        if r is None or math.isnan(r):
            return None
        return (f"Down {abs(r) * 100:.0f}% in 3 months" if r <= -0.05
                else f"Up {r * 100:.0f}% in 3 months" if r >= 0.05 else "Flat over 3 months")
    if f == 'ret120':
        return (f"Down {abs(v) * 100:.0f}% in 6 months" if v <= -0.05
                else f"Up {v * 100:.0f}% in 6 months" if v >= 0.05 else "Flat over 6 months")
    if f in ('dd252', 'pos252', 'bs_hi252'):
        d = row.get('dd252')
        if d is None or math.isnan(d):
            return None
        return "At its 1-year high" if d > -0.03 else f"{abs(d) * 100:.0f}% below its 1-year high"
    if f in ('offlow252', 'bs_lo252', 'fall_depth'):
        o_ = row.get('offlow252')
        if o_ is None or math.isnan(o_):
            return None
        return "Sitting at its 1-year low" if o_ < 0.03 else f"{o_ * 100:.0f}% above its 1-year low"
    if f in ('pos20', 'pos60', 'offlow20', 'bs_lo20', 'bs_hi20'):
        p = row.get('pos20')
        if p is None or math.isnan(p):
            return None
        return ("Near the top of its 20-day range" if p >= 0.7
                else "Near the bottom of its 20-day range" if p <= 0.3
                else "Mid-way in its 20-day range")
    if f in ('brk20', 'brk60'):
        return ("Breaking above its recent high" if v >= 0
                else f"{abs(v) * 100:.0f}% under its recent high")
    if f in ('range20', 'range60', 'contraction', 'rk_range20', 'ma_cluster'):
        r = row.get('range20')
        if r is None or math.isnan(r):
            return None
        return (f"Tight base — only {r * 100:.0f}% range in 20 days" if r <= 0.12
                else f"Wide swings — {r * 100:.0f}% range in 20 days" if r >= 0.25
                else f"{r * 100:.0f}% range over 20 days")
    if f in ('atr_pct', 'vol20', 'vol_ratio'):
        a = row.get('atr_pct')
        if a is None or math.isnan(a):
            return None
        return f"Calm price action ({a * 100:.1f}% a day)" if a <= 0.025 else f"Volatile ({a * 100:.1f}% a day)"
    if f == 'zs20':
        return "Stretched above its 20-day band" if v >= 1.5 else \
               "Stretched below its 20-day band" if v <= -1.5 else "Inside its normal 20-day band"
    if f in ('rvol', 'rk_rvol'):
        r = row.get('rvol')
        if r is None or math.isnan(r):
            return None
        return (f"Volume {r:.1f}x normal today" if r >= 1.3
                else "Very quiet volume today" if r <= 0.6 else "Normal volume today")
    if f in ('rvol5', 'vtrend', 'dry3'):
        t = row.get('vtrend')
        if t is None or math.isnan(t):
            return None
        return "Volume building over recent weeks" if t >= 1.15 else \
               "Volume drying up" if t <= 0.85 else "Steady volume"
    if f == 'upvol20':
        return "Most volume is coming on up days" if v >= 0.55 else \
               "Most volume is coming on down days" if v <= 0.45 else "Balanced buying and selling"
    if f in ('clv', 'clv5'):
        c5 = row.get('clv5')
        if c5 is None or math.isnan(c5):
            return None
        return "Closing near its daily highs" if c5 >= 0.6 else \
               "Closing near its daily lows" if c5 <= 0.4 else "Closing mid-range"
    if f == 'up_streak':
        return f"{int(v)} up days in a row" if v >= 2 else None
    if f == 'dn_streak':
        return f"{int(v)} down days in a row" if v >= 2 else None
    if f in ('lim_up10', 'max_ret20'):
        n = row.get('lim_up10') or 0
        return f"Hit the upper circuit {int(n)}x in 10 days" if n >= 1 else "No circuit-limit jumps lately"
    if f == 'lim_dn10':
        return f"Hit the lower circuit {int(v)}x in 10 days" if v >= 1 else None
    if f in ('rsi14', 'rsi3'):
        r = row.get('rsi14')
        if r is None or math.isnan(r):
            return None
        tag = "oversold" if r < 32 else "overbought" if r > 68 else "neutral"
        return f"RSI {r:.0f} ({tag})"
    if f in ('sec_flow',):
        return (f"Money moving INTO its sector ({v:.1f}x its usual share)" if v >= 1.15
                else f"Money leaving its sector ({v:.1f}x its usual share)" if v <= 0.85
                else "Sector getting its usual share of money")
    if f in ('sec_rs5', 'sec_rs20', 'sec_breadth_rel'):
        return "Its sector is leading the market" if v > 0 else "Its sector is lagging the market"
    if f in ('illiq20', 'rk_turn'):
        t = row.get('rk_turn')
        if t is None or math.isnan(t):
            return None
        return ("Heavily traded big name" if t >= 0.7
                else "Small, quiet stock (moves fast — buy small)" if t <= 0.3 else None)
    if f == 'log_price':
        p = row.get('close_raw')
        return f"Low-priced stock ({p:.1f} Tk)" if p is not None and p < 15 else None
    return None


# Market-wide inputs are identical for every stock on a day, so they explain
# the LIGHT, not why one stock outranks another — keep them out of per-stock whys.
_MARKET_FEATS = {'breadth50', 'breadth20', 'breadth200', 'breadth_chg10', 'breadth_chg3', 'adv',
                 'adv5', 'mret5', 'mret20', 'mturn_ratio', 'mkt_vol20', 'dow'}

_GROUPS = {
    'trend': ['d_sma20', 'd_sma50', 'd_sma200', 'd_sma420', 'sl_sma20', 'sl_sma50', 'sl_sma200', 'stack'],
    'returns': ['ret1', 'ret2', 'ret5', 'ret10', 'ret20', 'ret60', 'ret120', 'rs20', 'rs60',
                'rk_ret5', 'rk_ret20', 'rk_ret60'],
    'high': ['dd252', 'pos252', 'bs_hi252'],
    'low': ['offlow252', 'bs_lo252', 'fall_depth'],
    'range': ['pos20', 'pos60', 'offlow20', 'bs_lo20', 'bs_hi20', 'brk20', 'brk60'],
    'coil': ['range20', 'range60', 'contraction', 'rk_range20', 'ma_cluster', 'atr_pct', 'vol20',
             'vol_ratio', 'zs20'],
    'volume': ['rvol', 'rk_rvol', 'rvol5', 'vtrend', 'dry3', 'upvol20'],
    'candle': ['clv', 'clv5', 'up_streak', 'dn_streak', 'lim_up10', 'lim_dn10', 'max_ret20',
               'rsi14', 'rsi3'],
    'sector': ['sec_flow', 'sec_rs5', 'sec_rs20', 'sec_breadth_rel'],
    'liquidity': ['illiq20', 'rk_turn', 'log_price'],
}


def _reasons(contrib_row: np.ndarray, feats: list, row: dict):
    """(why[<=3], caution|None) from one stock's contribution vector."""
    idx = {f: i for i, f in enumerate(feats)}
    scored = []
    for g, members in _GROUPS.items():
        ms = [(f, contrib_row[idx[f]]) for f in members if f in idx]
        if not ms:
            continue
        total = sum(c for _, c in ms)
        scored.append((total, g, ms))
    scored.sort(key=lambda t: t[0], reverse=True)
    why, seen = [], set()
    for total, g, ms in scored:
        if total <= 0.01 or len(why) >= 3:
            break
        for f, _c in sorted(ms, key=lambda t: t[1], reverse=True):
            ph = _phrase(f, row.get(f), row)
            if ph and ph not in seen:
                why.append(ph); seen.add(ph)
                break
    caution = None
    if scored and scored[-1][0] < -0.03:
        _t, _g, ms = scored[-1]
        for f, _c in sorted(ms, key=lambda t: t[1]):
            ph = _phrase(f, row.get(f), row)
            if ph and ph not in seen:
                caution = ph
                break
    return why, caution


# ------------------------------------------------------------------------- #
# Setup tag — the three old menus, now one label per stock
# ------------------------------------------------------------------------- #
def setup_type(r: dict) -> str:
    def g(k, d=float('nan')):
        v = r.get(k, d)
        return d if v is None else v
    fallen = g('dd252') <= -0.25 and g('offlow252') <= 0.45
    coil = g('range20') <= 0.15 and abs(g('d_sma20')) <= 0.10 and g('above200') >= 1
    uptrend = g('stack') >= 3 and g('d_sma200') > 0 and g('sl_sma200') > 0
    breakout = g('brk20') >= -0.01 and g('rvol') >= 1.5
    if uptrend and (breakout or g('ret60') >= 0.15):
        return 'MOMENTUM'
    if coil:
        return 'COIL'
    if fallen:
        return 'REBOUND'
    if uptrend:
        return 'MOMENTUM'
    return 'OTHER'


def _hold_until(as_of: str, sessions: int = HOLD_SESSIONS) -> str:
    """Calendar date ~`sessions` DSE trading days ahead (Sun-Thu; holidays unknown)."""
    d = datetime.strptime(as_of, '%Y-%m-%d')
    left = sessions
    while left > 0:
        d += timedelta(days=1)
        if d.weekday() not in (4, 5):          # Fri=4, Sat=5 are the DSE weekend
            left -= 1
    return d.strftime('%Y-%m-%d')


def _tick(x: float) -> float:
    return round(math.floor(x * 10 + 1e-9) / 10.0, 1)


def _f(x, nd=3):
    if x is None:
        return None
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if (math.isnan(x) or math.isinf(x)) else round(x, nd)


_LIGHT_COPY = {
    'GREEN': ("Market is healthy — buying is ON",
              "More stocks are holding their averages and the market trend supports buying. "
              "Buy-list stocks on days like this won about half the time, and the winners were "
              "almost twice the size of the losers."),
    'AMBER': ("Market is slipping — be careful",
              "Breadth is holding, but the market is still under its 50-day average. The same "
              "stocks bought on days like this lost a little on average. Skip, or buy very small."),
    'RED': ("Market is falling — NO new buys",
            "Fewer and fewer stocks are holding their averages. Even the best-ranked picks lost "
            "money on days like this. Keep what you hold; do not add."),
}


def scan(engine, now: datetime | None = None, as_of: str | None = None) -> dict:
    """Full Buy Radar result for the latest (or a past) trading day."""
    now = now or datetime.now(BD_TZ)
    today = now.strftime('%Y-%m-%d')
    latest = str(pd.read_sql_query(text("SELECT MAX(date) AS d FROM stock_data"),
                                   engine)['d'].iloc[0])[:10]
    replay = as_of is not None and as_of != latest
    as_of = as_of or latest

    # Intraday = today's bars are still being updated. Scale partial volume up.
    frac = session_fraction(now)
    intraday_guess = (not replay) and as_of == today and 0.0 < frac < 1.0
    vol_scale = 1.0 / max(frac, 0.10) if intraday_guess else 1.0
    df, extras, as_of, is_final = build_frame(engine, as_of=as_of, vol_scale=vol_scale)
    if is_final and vol_scale != 1.0:               # final bars landed: no projection
        vol_scale = 1.0
        df, extras, as_of, is_final = build_frame(engine, as_of=as_of, vol_scale=1.0)
    intraday = bool(intraday_guess and not is_final)
    if df is None:
        return {'as_of': as_of, 'error': 'no data', 'stocks': [], 'picks': []}

    model = get_model()
    feats = model.features
    T = df[df['date'] == as_of].reset_index(drop=True)
    if T.empty:
        return {'as_of': as_of, 'error': 'no rows for the latest date', 'stocks': [], 'picks': []}

    # ---- market light (same value on every row of the day) ----
    m = T.iloc[0]
    light = market_light(m['breadth20'], m['breadth50'], m['breadth_chg10'], m['idx_d50'])
    hist = (df.groupby('date', sort=True)
              .agg(b20=('breadth20', 'first'), b50=('breadth50', 'first'),
                   chg=('breadth_chg10', 'first'), idx=('idx_d50', 'first')).tail(30))
    light_hist = [{'date': d, 'state': str(market_light(r.b20, r.b50, r.chg, r.idx)),
                   'breadth50': _f(r.b50, 1)} for d, r in hist.iterrows()
                  if not (math.isnan(r.chg) or math.isnan(r.idx))]
    title, note = _LIGHT_COPY[light]
    washout = bool(m['breadth50'] < WASHOUT_BREADTH)
    light_block = {
        'state': light, 'title': title, 'note': note,
        'breadth20': _f(m['breadth20'], 1), 'breadth50': _f(m['breadth50'], 1),
        'breadth200': _f(m['breadth200'], 1), 'breadth_chg10': _f(m['breadth_chg10'], 1),
        'index_vs_50d_pct': _f(m['idx_d50'] * 100, 2), 'washout': washout,
        'checks': [
            {'label': 'Short-term breadth above medium-term',
             'ok': bool(m['breadth20'] > m['breadth50']),
             'detail': f"{m['breadth20']:.0f}% of stocks above their 20-day avg vs "
                       f"{m['breadth50']:.0f}% above their 50-day"},
            {'label': 'Breadth not falling (10 sessions)', 'ok': bool(m['breadth_chg10'] >= 0),
             'detail': f"{m['breadth_chg10']:+.0f} points vs two weeks ago"},
            {'label': 'Market above its 50-day average', 'ok': bool(m['idx_d50'] > 0),
             'detail': f"{m['idx_d50'] * 100:+.1f}%" + (" (washed out — bounce zone)" if washout else "")},
        ],
        'history': light_hist,
    }

    # ---- score ----
    X = T[feats].to_numpy(dtype=float)
    p_win, contrib, _bias = model.contributions(X)
    p_ret = model.predict_ret(X)
    T['p_win'], T['p_ret'] = p_win, p_ret
    locked = (T['ret1'] >= 0.09) & (T['clv'] >= 0.95)
    T['locked'] = locked
    buyable = (T['liquid'] & (T['turn20'] >= MIN_BUY_TURNOVER) & (T['close_raw'] >= MIN_PRICE)
               & ~locked)
    T['buyable'] = buyable
    T['r_win'] = T['p_win'].where(buyable).rank(pct=True)
    T['r_ret'] = T['p_ret'].where(buyable).rank(pct=True)
    T['score'] = (T['r_win'] + T['r_ret']) / 2.0 * 100.0
    B = T[buyable].sort_values('score', ascending=False).reset_index().rename(columns={'index': 'row_i'})
    n_buy = len(B)

    meta = model.meta
    trade = meta.get('trade') or {}
    min_score = float(trade.get('buy_min_score', BUY_MIN_SCORE))
    min_pwin = float(trade.get('buy_min_pwin', BUY_MIN_PWIN))
    grade_word = {'GREEN': 'BUY', 'AMBER': 'CAREFUL', 'RED': 'WAIT'}[light]

    hold_until = _hold_until(as_of)
    stocks = []
    for rank, row in enumerate(B.to_dict('records'), start=1):
        ex = extras.get(row['ticker'], {})
        why, caution = _reasons(contrib[int(row['row_i'])], feats, row)
        price = float(row['close_raw'])
        is_z = ex.get('category') == 'Z'
        flags = []
        if is_z:
            flags.append('Z')
        if ex.get('recent_action'):
            flags.append('ADJ')
        if row['lim_up10'] and row['lim_up10'] >= 2:
            flags.append('HOT')
        passes = bool(row['score'] >= min_score and row['p_win'] >= min_pwin)
        # Z-category (junk board, slower settlement) never gets a BUY — a safety
        # rule, not a backtested one (DSE category history isn't available).
        verdict = None
        if passes:
            verdict = 'SKIP_Z' if is_z else grade_word
        elif row['score'] >= min_score:
            verdict = 'NEAR'                       # top 10% by rank, but under the 50% bar
        spark = ex.get('spark')
        if spark is not None and len(spark) > 30:
            spark = spark[np.unique(np.linspace(0, len(spark) - 1, 30).astype(int))]
        stocks.append({
            'rank': rank,
            'ticker': row['ticker'],
            'sector': row.get('sector'),
            'category': ex.get('category'),
            'price': _f(price, 2),
            'day_pct': _f(row['ret1'] * 100, 2),
            'score': _f(row['score'], 1),
            'win_pct': float(math.floor(row['p_win'] * 100 + 1e-9)),   # floor: 49.6 must not read as 50
            'setup': setup_type(row),
            'verdict': verdict,
            'why': why,
            'caution': ("Z-category: junk board, slower settlement" if is_z else caution),
            'flags': flags,
            'stop': _tick(price * (1 - STOP_PCT / 100.0)),
            'hold_until': hold_until,
            'rvol': _f(row['rvol'], 2),
            'rsi': _f(row['rsi14'], 0),
            'below_high_pct': _f(row['dd252'] * 100, 1),
            'above_low_pct': _f(row['offlow252'] * 100, 1),
            'range20_pct': _f(row['range20'] * 100, 1),
            'vs_sma20_pct': _f(row['d_sma20'] * 100, 1),
            'vs_sma200_pct': _f(row['d_sma200'] * 100, 1),
            'ret20_pct': _f(row['ret20'] * 100, 1),
            'ret60_pct': _f(row['ret60'] * 100, 1),
            'turnover20': int(row['turn20']) if not math.isnan(row['turn20']) else None,
            'day_low': _f(ex.get('day_low'), 2), 'day_high': _f(ex.get('day_high'), 2),
            'spark': [round(float(x), 2) for x in spark] if spark is not None else [],
        })

    # The list the owner acts on: every buy-grade name, best first. No cap.
    picks = [s_ for s_ in stocks if s_['verdict'] in ('BUY', 'CAREFUL', 'WAIT')]
    for i, s_ in enumerate(picks, start=1):
        s_['pos'] = i
        s_['strongest'] = i <= STRONGEST_N
    if light == 'GREEN':
        verdict = 'BUY' if picks else 'NONE'       # NONE = green, but nothing clears the bar
    else:
        verdict = grade_word

    # One-sector warning. Must also fire on a SHORT list (3 of 3 in one sector is
    # the most concentrated case there is).
    sector_note = None
    if len(picks) >= 2:
        sec = pd.Series([s_['sector'] or 'Unknown' for s_ in picks]).value_counts()
        top, k, n_p = sec.index[0], int(sec.iloc[0]), len(picks)
        if k == n_p:
            sector_note = (f"All {k} are {top} — one sector, so they tend to rise and fall together. "
                           f"Buy smaller.")
        elif (k >= 2 and k / n_p >= 0.5) or (k >= 3 and k / n_p >= 0.4):
            sector_note = f"{k} of {n_p} are {top} — don't put everything in one sector."

    counts = {'buyable': n_buy, 'scanned': int(len(T)), 'buy_grade': len(picks),
              'near': sum(1 for s_ in stocks if s_['verdict'] == 'NEAR'),
              'coil': sum(1 for s_ in stocks if s_['setup'] == 'COIL'),
              'rebound': sum(1 for s_ in stocks if s_['setup'] == 'REBOUND'),
              'momentum': sum(1 for s_ in stocks if s_['setup'] == 'MOMENTUM'),
              'other': sum(1 for s_ in stocks if s_['setup'] == 'OTHER'),
              'locked_limit_up': int(locked.sum())}
    return {
        'as_of': as_of,
        'updated_at': now.isoformat(timespec='seconds'),
        'intraday': intraday,
        'is_final': bool(is_final),
        'session_progress': _f(session_progress(now) if intraday else 1.0, 2),
        'volume_projection': _f(vol_scale, 2),
        'light': light_block,
        'verdict': verdict,
        'picks': picks,
        'sector_note': sector_note,
        'stocks': stocks,
        'counts': counts,
        'rules': {'hold_sessions': HOLD_SESSIONS, 'stop_pct': STOP_PCT,
                  'min_turnover': MIN_BUY_TURNOVER, 'hold_until': hold_until,
                  'buy_min_score': min_score, 'buy_min_pwin_pct': min_pwin * 100,
                  'strongest_n': STRONGEST_N},
        'track_record': meta.get('track_record'),
        'model': {'trained_through': meta.get('trained_through'),
                  'trained_at': meta.get('trained_at'), 'features': len(feats),
                  'train_rows': meta.get('train_rows')},
    }
