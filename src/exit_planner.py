"""Sell plan — a target price, a hold-until date and a stop for every holding.

The portfolio page used to run hand-written rules (-7% stop, 2x ATR trailing
stop, "zombie" exit after 10 days). exit_plan_study.py replayed them and ~60
alternatives on 2018-2026 data (model scores out-of-sample, net of 1% costs).
Average result per trade:

                                    Buy Radar buys   reversal buys   any stock
    old portfolio rules                  +0.3%           +2.1%         -0.7%
    hold 30 sessions, -15% stop          +3.4%           +1.1%         -1.0%
    THIS PLAN                            +4.0%           +2.5%         +0.3%

What the study found, and what this module therefore does:

  HOLD-UNTIL DATE   The date does most of the work. 30 sessions after the buy
                    (20 for a reversal buy). On that day the plan looks at the
                    close: still above its 20-day average, in profit, and the
                    market light is not RED -> the date moves 5 sessions later
                    (60 sessions at most). Otherwise: sell.
  MARKET EXIT       10 RED market-light closes in a row -> sell next session.
                    This rule helped every kind of holding, every year tested.
  STOP              -15% from the buy price (-10% for a reversal buy, the
                    playbook the reversal emails already state). A resting
                    order: it counts the moment the low touches it.
  TARGET            Near targets COST money on trend holdings (+10% target:
                    +1.5% per trade instead of +3.4%), so the target is far and
                    it moves: 30% above the 20-day average (never under +10% on
                    the buy price). Once the stock closes past it, sell on the
                    first lower close. Reversal buys are bounces, not trends —
                    a fixed +25% target tested best there.

Each holding's plan is REPLAYED from its buy date on every request (prices +
the stored market light), so nothing can drift out of sync, and the first rule
that fires ends the plan exactly as it did in the backtest.

The owner can also set their OWN sell date per holding; the dashboard and an
email remind them when it arrives. Emails go out once per event.
"""
from __future__ import annotations

import html as _html
import json
import logging
import math
import os
import threading
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytz
from sqlalchemy import bindparam, text

from src import market_clock
from src.opp_features import adjust_ohlc, clean_ohlc

logger = logging.getLogger(__name__)

BD_TZ = pytz.timezone('Asia/Dhaka')

# ---- the plan (every number below is from exit_plan_study.py) -------------- #
HOLD_TREND = 30            # sessions
HOLD_BOUNCE = 20
STOP_TREND = 15.0          # % under the buy price
STOP_BOUNCE = 10.0
TARGET_BOUNCE = 25.0       # % over the buy price (fixed)
STRETCH = 30.0             # trend target: % over the 20-day average ...
MIN_GAIN = 10.0            # ... and at least this % over the buy price
EXT_STEP = 5               # sessions added when the date extends
HOLD_MAX = 60              # the date never extends past this many sessions
RED_RUN = 10               # RED closes in a row that end the plan

TAG_WINDOW_DAYS = 7        # a signal this many calendar days before the buy tags it
FRESH_SESSIONS = 5         # an event stays in the dashboard banner this long
LIGHT_BACKFILL = 260       # sessions of market light kept for the replay
MAX_TRIES = 3              # email attempts per event

_SETUP_LABEL = {'REVERSAL': 'Reversal buy', 'RADAR': 'Buy Radar pick', 'OWN': 'Your pick'}

_TABLES_READY = False
_LIGHT_LOCK = threading.Lock()
_LIGHT_STATE = {'ok': None, 'tried': None}
_SESS_CACHE: dict = {}


# ------------------------------------------------------------------------- #
# Small helpers
# ------------------------------------------------------------------------- #
def _today(now: datetime | None = None) -> str:
    return (now or datetime.now(BD_TZ)).strftime('%Y-%m-%d')


def _add_sessions(d: str, n: int) -> str:
    """Calendar date `n` DSE sessions after `d` (Sun-Thu; holidays not known)."""
    x = datetime.strptime(d, '%Y-%m-%d')
    left = n
    while left > 0:
        x += timedelta(days=1)
        if x.weekday() not in (4, 5):              # Fri, Sat = DSE weekend
            left -= 1
    return x.strftime('%Y-%m-%d')


def _nice(d: str | None) -> str:
    if not d:
        return '—'
    try:
        x = datetime.strptime(d[:10], '%Y-%m-%d')
    except ValueError:
        return d
    out = f"{x.strftime('%a')} {x.day} {x.strftime('%b')}"
    return out if x.year == datetime.now(BD_TZ).year else f"{out} {x.year}"


def _px(x) -> float | None:
    if x is None:
        return None
    x = float(x)
    return None if (math.isnan(x) or math.isinf(x)) else round(x, 2)


def _tick_down(x: float) -> float:
    return round(math.floor(x * 10 + 1e-9) / 10.0, 1)


def _tick_up(x: float) -> float:
    return round(math.ceil(x * 10 - 1e-9) / 10.0, 1)


# ------------------------------------------------------------------------- #
# Storage
# ------------------------------------------------------------------------- #
def ensure_tables(engine) -> None:
    global _TABLES_READY
    if _TABLES_READY:
        return
    with engine.begin() as cx:
        # One row per market session: the Buy Radar light at that day's close.
        cx.execute(text("""CREATE TABLE IF NOT EXISTS market_light_log (
            date TEXT PRIMARY KEY, state TEXT NOT NULL, is_final INTEGER DEFAULT 1,
            updated_at TEXT)"""))
        # Per holding: the owner's own sell date + which alerts were already sent.
        # Kept OUT of the portfolio table on purpose (pg_backup mirrors that one
        # column-for-column).
        cx.execute(text("""CREATE TABLE IF NOT EXISTS position_plan (
            user_id INTEGER NOT NULL, ticker TEXT NOT NULL, purchase_date TEXT,
            my_date TEXT, notified TEXT, updated_at TEXT,
            PRIMARY KEY (user_id, ticker))"""))
    _TABLES_READY = True


def _latest(engine) -> tuple:
    """(latest real trading date, are all of its rows final). Holidays are stored
    as close=0 rows, so MAX(date) alone can point at a day with no prices."""
    recent = (datetime.now(BD_TZ) - timedelta(days=40)).strftime('%Y-%m-%d')
    df = pd.read_sql_query(text(
        "SELECT date, COUNT(*) AS n, MIN(COALESCE(is_final, 1)) AS f FROM stock_data "
        "WHERE date >= :c AND close > 0 GROUP BY date HAVING COUNT(*) >= 30 "
        "ORDER BY date DESC LIMIT 1"), engine, params={'c': recent})
    if df.empty:
        df = pd.read_sql_query(text(
            "SELECT date, COUNT(*) AS n, MIN(COALESCE(is_final, 1)) AS f FROM stock_data "
            "WHERE close > 0 GROUP BY date HAVING COUNT(*) >= 30 ORDER BY date DESC LIMIT 1"), engine)
    if df.empty:
        return None, False
    return str(df['date'].iloc[0])[:10], bool(int(df['f'].iloc[0]) >= 1)


def _sessions(engine, after: str, as_of: str) -> list:
    """Market sessions with `after` < date <= as_of, oldest first."""
    key = (after, as_of)
    hit = _SESS_CACHE.get(key)
    if hit is not None:
        return hit
    df = pd.read_sql_query(text(
        "SELECT date FROM stock_data WHERE date > :a AND date <= :b AND close > 0 "
        "GROUP BY date HAVING COUNT(*) >= 30 ORDER BY date"), engine, params={'a': after, 'b': as_of + '~'})
    out = sorted({str(d)[:10] for d in df['date']})
    out = [d for d in out if after < d <= as_of]
    if len(_SESS_CACHE) > 64:
        _SESS_CACHE.clear()
    _SESS_CACHE[key] = out
    return out


def _upsert_light(engine, rows: list, as_of: str, day_final: bool) -> None:
    """rows: [(date, state)]. Past days are final; today's follows `day_final`."""
    rows = [(str(d)[:10], str(s)) for d, s in rows if d and s]
    if not rows:
        return
    stamp = datetime.now(BD_TZ).isoformat(timespec='seconds')
    with engine.begin() as cx:
        cx.execute(text("DELETE FROM market_light_log WHERE date IN :ds")
                   .bindparams(bindparam('ds', expanding=True)), {'ds': [d for d, _ in rows]})
        cx.execute(text("INSERT INTO market_light_log (date, state, is_final, updated_at) "
                        "VALUES (:d, :s, :f, :u)"),
                   [{'d': d, 's': s, 'f': 1 if (d < as_of or (d == as_of and day_final)) else 0, 'u': stamp}
                    for d, s in rows if d <= as_of])


def sync_light(engine, radar_result: dict | None = None, wait: bool = True) -> None:
    """Keep market_light_log current.

    wait=False (page requests): never queue behind the scrape job's sync and
    never run the heavy light_history() rebuild inside a request — if the lock
    is busy, the job is already doing the work, so the page reads what is
    stored. Holdings used to hang on "loading" while the job held this lock.

    After every scrape the caller passes the fresh Buy Radar scan (its 30-day
    light history costs nothing extra). Anything still missing in the last 70
    sessions — first run, or a long outage — is rebuilt once per data day with
    opportunity_engine.light_history() (~3 s).
    """
    ensure_tables(engine)
    as_of, day_final = _latest(engine)
    if not as_of:
        return
    key = (as_of, day_final)
    if not _LIGHT_LOCK.acquire(blocking=wait):
        return
    try:
        if radar_result and (radar_result.get('light') or {}).get('history'):
            src_final = bool(radar_result.get('is_final'))
            _upsert_light(engine, [(h['date'], h['state']) for h in radar_result['light']['history']],
                          as_of, day_final and src_final)
        elif _LIGHT_STATE['ok'] == key:
            return
        start = (datetime.strptime(as_of, '%Y-%m-%d') - timedelta(days=115)).strftime('%Y-%m-%d')
        need = _sessions(engine, start, as_of)[-70:]
        have = pd.read_sql_query(text("SELECT date, is_final FROM market_light_log WHERE date >= :c"),
                                 engine, params={'c': need[0] if need else as_of})
        got = {str(d)[:10]: int(f or 0) for d, f in zip(have['date'], have['is_final'])}
        missing = [d for d in need if d not in got or (d == as_of and day_final and not got[d])]
        if missing and not wait:
            return                                  # leave the rebuild to the scrape job
        if missing and _LIGHT_STATE['tried'] != key:
            _LIGHT_STATE['tried'] = key
            try:
                from src.opportunity_engine import light_history
                hist, _a, fin = light_history(engine, LIGHT_BACKFILL)
                _upsert_light(engine, [(h['date'], h['state']) for h in hist], as_of, day_final and bool(fin))
                logger.info(f"sell plan: market light rebuilt ({len(hist)} sessions, {len(missing)} were missing)")
            except Exception as e:
                logger.error(f"sell plan: market light rebuild failed: {e}")
        _LIGHT_STATE['ok'] = key
    finally:
        _LIGHT_LOCK.release()


def _light_maps(engine, start: str) -> tuple:
    """({date: state}, {date: RED closes in a row}, {date: is_final})."""
    df = pd.read_sql_query(text(
        "SELECT date, state, is_final FROM market_light_log WHERE date >= :c ORDER BY date"),
        engine, params={'c': start})
    state, run, final = {}, {}, {}
    n = 0
    for d, s, f in zip(df['date'], df['state'], df['is_final']):
        d = str(d)[:10]
        n = n + 1 if s == 'RED' else 0
        state[d], run[d], final[d] = str(s), n, bool(int(f or 0))
    return state, run, final


def _plan_rows(engine, user_id: int | None = None) -> dict:
    q = "SELECT user_id, ticker, purchase_date, my_date, notified FROM position_plan"
    df = pd.read_sql_query(text(q + (" WHERE user_id = :u" if user_id is not None else "")),
                           engine, params={'u': user_id} if user_id is not None else {})
    out = {}
    for r in df.itertuples(index=False):
        try:
            sent = json.loads(r.notified) if isinstance(r.notified, str) and r.notified else {}
        except ValueError:
            sent = {}
        out[(int(r.user_id), str(r.ticker))] = {
            'purchase_date': r.purchase_date if isinstance(r.purchase_date, str) else None,
            'my_date': r.my_date if isinstance(r.my_date, str) and r.my_date else None,
            'notified': sent if isinstance(sent, dict) else {}}
    return out


def _save_row(engine, user_id: int, ticker: str, purchase_date, my_date, notified: dict) -> None:
    with engine.begin() as cx:
        cx.execute(text("DELETE FROM position_plan WHERE user_id = :u AND ticker = :t"),
                   {'u': user_id, 't': ticker})
        cx.execute(text("INSERT INTO position_plan (user_id, ticker, purchase_date, my_date, notified, updated_at) "
                        "VALUES (:u, :t, :p, :m, :n, :at)"),
                   {'u': user_id, 't': ticker, 'p': purchase_date, 'm': my_date,
                    'n': json.dumps(notified), 'at': datetime.now(BD_TZ).isoformat(timespec='seconds')})


def set_my_date(engine, user_id: int, ticker: str, my_date: str | None) -> None:
    """Store (or clear, with None) the owner's own sell date for one holding."""
    ensure_tables(engine)
    row = _plan_rows(engine, user_id).get((user_id, ticker)) or {'purchase_date': None, 'notified': {}}
    sent = {k: v for k, v in row['notified'].items() if not k.startswith('mine:')}
    _save_row(engine, user_id, ticker, row['purchase_date'], my_date, sent)


def clear_position(engine, user_id: int, ticker: str) -> None:
    """Forget a holding's date + alert state (called when it is sold)."""
    ensure_tables(engine)
    with engine.begin() as cx:
        cx.execute(text("DELETE FROM position_plan WHERE user_id = :u AND ticker = :t"),
                   {'u': user_id, 't': ticker})


# ------------------------------------------------------------------------- #
# Inputs for the replay
# ------------------------------------------------------------------------- #
def _load_bars(engine, tickers: list, start: str) -> dict:
    """ticker -> cleaned, back-adjusted daily arrays from `start` to today."""
    if not tickers:
        return {}
    df = pd.read_sql_query(
        text("SELECT ticker, date, open, high, low, close, volume FROM stock_data "
             "WHERE ticker IN :tks AND date >= :c AND close > 0 ORDER BY ticker, date")
        .bindparams(bindparam('tks', expanding=True)), engine, params={'tks': tickers, 'c': start})
    out = {}
    for col in ('open', 'high', 'low', 'close', 'volume'):
        df[col] = pd.to_numeric(df[col], errors='coerce')
    df = df.dropna(subset=['close'])
    df['date'] = df['date'].astype(str).str[:10]
    for tk, g in df.groupby('ticker', sort=False):
        g = g.drop_duplicates('date', keep='last')
        o, h, l, c = clean_ohlc(g['open'].to_numpy(dtype=float), g['high'].to_numpy(dtype=float),
                                g['low'].to_numpy(dtype=float), g['close'].to_numpy(dtype=float))
        o, h, l, c, f, _gaps = adjust_ohlc(o, h, l, c)
        out[str(tk)] = {
            'date': g['date'].to_numpy(), 'h': h, 'l': l, 'c': c, 'f': f,
            'sma20': pd.Series(c).rolling(20, min_periods=20).mean().to_numpy(),
            'idx': {d: i for i, d in enumerate(g['date'].to_numpy())},
        }
    return out


def _tags(engine, positions: list) -> dict:
    """ticker -> REVERSAL / RADAR / OWN, from what the app signalled near the buy."""
    out = {p['ticker']: 'OWN' for p in positions}
    if not positions:
        return out
    tks = [p['ticker'] for p in positions]
    first = min(p['purchase_date'] for p in positions)
    cut = (datetime.strptime(first, '%Y-%m-%d') - timedelta(days=TAG_WINDOW_DAYS)).strftime('%Y-%m-%d')
    rev, radar = {}, {}

    def add(store, tk, day):
        store.setdefault(str(tk), set()).add(str(day)[:10])

    try:
        df = pd.read_sql_query(
            text("SELECT ticker, fire_date FROM reversal_tracker WHERE ticker IN :tks AND fire_date >= :c")
            .bindparams(bindparam('tks', expanding=True)), engine, params={'tks': tks, 'c': cut})
        for tk, d in zip(df['ticker'], df['fire_date']):
            add(rev, tk, d)
    except Exception as e:
        logger.debug(f"sell plan: reversal_tracker lookup skipped: {e}")
    try:        # an intraday reversal email counts even if the signal faded by the close
        df = pd.read_sql_query(text(
            "SELECT day, tickers FROM radar_alert_log WHERE kind = 'reversal' AND day >= :c"),
            engine, params={'c': cut})
        for day, names in zip(df['day'], df['tickers']):
            for tk in str(names or '').split(','):
                if tk.strip() in out:
                    add(rev, tk.strip(), day)
    except Exception as e:
        logger.debug(f"sell plan: radar_alert_log lookup skipped: {e}")
    try:
        df = pd.read_sql_query(
            text("SELECT ticker, day FROM radar_picks_log WHERE ticker IN :tks AND day >= :c")
            .bindparams(bindparam('tks', expanding=True)), engine, params={'tks': tks, 'c': cut})
        for tk, d in zip(df['ticker'], df['day']):
            add(radar, tk, d)
    except Exception as e:
        logger.debug(f"sell plan: radar_picks_log lookup skipped: {e}")

    for p in positions:
        buy = p['purchase_date']
        lo = (datetime.strptime(buy, '%Y-%m-%d') - timedelta(days=TAG_WINDOW_DAYS)).strftime('%Y-%m-%d')
        if any(lo <= d <= buy for d in rev.get(p['ticker'], ())):
            out[p['ticker']] = 'REVERSAL'
        elif any(lo <= d <= buy for d in radar.get(p['ticker'], ())):
            out[p['ticker']] = 'RADAR'
    return out


# ------------------------------------------------------------------------- #
# The replay — one holding, from its buy date to today
# ------------------------------------------------------------------------- #
def _why_not(c, sma, basis, light_state, hz) -> list:
    why = []
    if not (sma is not None and math.isfinite(sma) and c > sma):
        why.append('below its 20-day average')
    if not c > basis:
        why.append('not in profit')
    if light_state == 'RED':
        why.append('market light is RED')
    if not why and hz + EXT_STEP > HOLD_MAX:
        why.append(f'held the maximum {HOLD_MAX} sessions')
    return why


def replay(pos: dict, S: dict | None, sess: list, light: dict, redrun: dict,
           as_of: str, day_final: bool, tag: str = 'OWN') -> dict:
    """The sell plan for one holding. Mirrors exit_plan_study.simulate()."""
    kind = 'BOUNCE' if tag == 'REVERSAL' else 'TREND'
    hold0 = HOLD_BOUNCE if kind == 'BOUNCE' else HOLD_TREND
    stop_pct = STOP_BOUNCE if kind == 'BOUNCE' else STOP_TREND
    buy = float(pos['buy_price'])
    buy_date = pos['purchase_date']
    k_now = len(sess)

    plan = {
        'setup': tag, 'setup_label': _SETUP_LABEL[tag], 'kind': kind,
        'status': 'HOLD', 'code': 'HOLD', 'label': 'HOLD', 'reason': '',
        'target_price': None, 'target_pct': None, 'to_target_pct': None,
        'target_kind': 'fixed' if kind == 'BOUNCE' else 'moving', 'target_reached': False,
        'stop_price': _tick_down(buy * (1 - stop_pct / 100.0)), 'stop_pct': stop_pct,
        'hold_until': None, 'hold_max': None, 'sessions_held': k_now, 'sessions_left': None,
        'extended': 0, 'ended': None, 'armed_on': None, 'decide': None,
        'my_date': None, 'my_due': False, 'price_adjusted': False, 'fresh': False,
        'falling': False,              # target reached earlier AND lower today (live bar)
        'as_of': as_of, 'is_final': bool(day_final), 'events': [],
        'rules': {'hold': hold0, 'max': HOLD_MAX, 'ext': EXT_STEP, 'stop': stop_pct, 'red_run': RED_RUN,
                  'target': TARGET_BOUNCE if kind == 'BOUNCE' else STRETCH, 'min_gain': MIN_GAIN},
    }

    def date_of(k: int) -> str:
        """Calendar date of the k-th session after the buy (real if past, else projected)."""
        return sess[k - 1] if 1 <= k <= k_now else _add_sessions(as_of, k - k_now)

    if S is None or not len(S['c']):
        plan['hold_until'] = date_of(hold0)
        plan['sessions_left'] = max(hold0 - k_now, 0)
        plan['reason'] = 'No price history for this stock yet — showing the default plan.'
        return plan

    dates, H, L, C, SMA, idx = S['date'], S['h'], S['l'], S['c'], S['sma20'], S['idx']
    # A bonus/split since the buy makes old prices incomparable: move the buy
    # price onto today's scale so the stop and target stay honest.
    i0 = int(np.searchsorted(dates, buy_date, side='right')) - 1
    f0 = float(S['f'][max(i0, 0)])
    basis = buy * f0
    plan['price_adjusted'] = abs(f0 - 1.0) > 0.01
    stop_px = basis * (1 - stop_pct / 100.0)
    tgt_fixed = basis * (1 + TARGET_BOUNCE / 100.0)

    hz, armed, armed_on, ended, why_not = hold0, False, None, None, []
    ext, last_i = [], i0
    for k, d in enumerate(sess, start=1):
        i = idx.get(d)
        if i is not None:
            if k >= 2:                                   # T+2: day 2 is the first day it can be sold
                if L[i] <= stop_px:
                    ended = ('STOP', d)
                    break
                if kind == 'BOUNCE' and H[i] >= tgt_fixed:
                    ended = ('TARGET', d)
                    break
            last_i = i
        if d == as_of and not day_final:                 # close-of-day rules wait for the close
            break
        if last_i < 0:
            continue
        c, sma = float(C[last_i]), float(SMA[last_i])
        if k >= hz:                                      # the hold-until date: extend, or done
            why_not = _why_not(c, sma, basis, light.get(d), hz)
            if not why_not:
                hz += EXT_STEP
                ext.append((d, hz))
            else:
                ended = ('DATE', d)
                break
        if redrun.get(d, 0) >= RED_RUN:
            ended = ('MARKET', d)
            break
        if kind == 'TREND' and i is not None:
            if armed and i >= 1 and c < float(C[i - 1]):
                ended = ('TARGET_DONE', d)
                break
            if not armed and math.isfinite(sma) and c >= sma * (1 + STRETCH / 100.0) \
                    and c >= basis * (1 + MIN_GAIN / 100.0):
                armed, armed_on = True, d

    # ---- prices shown ----
    last = float(C[-1])
    live_bar = bool(dates[-1] == as_of and not day_final)   # today's bar is still moving
    if kind == 'BOUNCE':
        target = tgt_fixed
    else:
        # "close >= 1.30 x 20-day average" where the average includes that close:
        # solve for the close. Intraday -> today's level; after the close -> tomorrow's.
        prior = C[-20:-1] if live_bar else C[-19:]
        target = None
        if len(prior) >= 19:
            m = 1 + STRETCH / 100.0
            target = max(m * float(prior.sum()) / (20.0 - m), basis * (1 + MIN_GAIN / 100.0))
    plan['stop_price'] = _tick_down(stop_px)
    if target is not None:
        plan['target_price'] = _tick_up(target)
        plan['target_pct'] = round((target / basis - 1.0) * 100.0, 1)
        plan['to_target_pct'] = round((target / last - 1.0) * 100.0, 1) if last > 0 else None
    plan['basis_price'] = _px(basis)
    plan['last_price'] = _px(last)
    plan['pl_pct'] = round((last / basis - 1.0) * 100.0, 1) if basis > 0 else None
    plan['extended'] = len(ext)
    plan['armed_on'] = armed_on
    plan['target_reached'] = bool(armed or (ended and ended[0] in ('TARGET', 'TARGET_DONE')))
    plan['hold_until'] = date_of(hz)
    plan['hold_max'] = date_of(HOLD_MAX) if hz < HOLD_MAX else None
    plan['sessions_left'] = max(hz - k_now, 0)

    # ---- timeline ----
    ev = [{'date': buy_date, 'text': f"Bought at {buy:g}. Plan: hold {hold0} sessions, to {_nice(date_of(hold0))}."}]
    for d, new_hz in ext:
        ev.append({'date': d, 'text': f"Still strong on the hold date — moved to {_nice(date_of(new_hz))}."})
    if armed_on:
        ev.append({'date': armed_on, 'text': 'Closed above its target.'})

    # ---- verdict ----
    tgt_txt = f"{plan['target_price']:g}" if plan['target_price'] is not None else '—'
    if ended:
        code, d = ended
        plan['status'], plan['code'] = 'SELL', code
        plan['ended'] = {'code': code, 'date': d}
        if code == 'STOP':
            plan['label'] = 'SELL · stop hit'
            plan['reason'] = f"Fell to the stop ({plan['stop_price']:g}) on {_nice(d)}. The plan sells there."
        elif code == 'TARGET':
            plan['label'] = 'SELL · target hit'
            plan['reason'] = f"Reached the target ({tgt_txt}) on {_nice(d)}. Take the profit."
        elif code == 'TARGET_DONE':
            plan['label'] = 'SELL · target done'
            plan['reason'] = (f"Closed above its target on {_nice(armed_on)}, then closed lower on {_nice(d)}. "
                              f"Take the profit.")
        elif code == 'DATE':
            plan['label'] = 'SELL · date reached'
            plan['reason'] = (f"Hold date reached on {_nice(d)}. Not extended: "
                              f"{', '.join(why_not) or 'conditions not met'}.")
        else:
            plan['label'] = 'SELL · market RED'
            plan['reason'] = (f"The market light was RED {RED_RUN} sessions in a row on {_nice(d)}. "
                              f"Holding through that lost money in tests.")
        ev.append({'date': d, 'text': plan['reason']})
        after = sum(1 for x in sess if x > d)
        plan['fresh'] = after <= FRESH_SESSIONS
        plan['sessions_left'] = 0
        plan['target_price'] = plan['target_pct'] = plan['to_target_pct'] = None
        if not plan['fresh']:
            # Old news: say plainly that the holding has outlived its plan.
            what = {'STOP': 'stop hit', 'TARGET': 'target hit', 'TARGET_DONE': 'target done',
                    'DATE': 'hold date reached', 'MARKET': f'market RED {RED_RUN} sessions'}[code]
            plan['label'] = 'PAST PLAN'
            plan['reason'] = (f"The plan ended on {_nice(d)} ({what}). Past that it is untested — "
                              f"sell, or set your own date.")
    elif k_now == 0:
        plan['code'], plan['label'] = 'NEW', 'HOLD · new'
        plan['reason'] = f"Just bought. It can be sold from {_nice(_add_sessions(as_of, 2))} (T+2)."
    else:
        c_now, sma_now = last, float(SMA[-1])
        if k_now >= hz and not day_final:                # the hold date is TODAY, market still open
            wn = _why_not(c_now, sma_now, basis, light.get(as_of), hz)
            plan['status'], plan['code'], plan['label'] = 'DECIDE', 'DATE_TODAY', 'DECIDE TODAY'
            plan['decide'] = 'extend' if not wn else 'sell'
            plan['fresh'] = True
            if not wn:
                plan['reason'] = (f"Hold date is today. Right now it would move {EXT_STEP} sessions later "
                                  f"(above its 20-day average, in profit, market not RED). Check near the close.")
            else:
                plan['reason'] = f"Hold date is today. Right now the plan says sell before the close: {', '.join(wn)}."
        elif armed:
            plan['status'], plan['code'], plan['label'] = 'TARGET', 'TARGET_REACHED', 'TARGET REACHED'
            plan['reason'] = f"Closed above its target on {_nice(armed_on)}. Sell on the first day it closes lower."
            if live_bar and len(C) >= 2 and c_now < float(C[-2]):
                plan['falling'] = True
                plan['reason'] += ' It is lower today — that is the sell signal if it closes like this.'
            plan['fresh'] = True
        else:
            left = hz - k_now
            when = 'tomorrow' if left == 1 else f"in {left} sessions"
            if kind == 'BOUNCE':
                plan['reason'] = (f"Hold date is {when}. Sell earlier at the target ({tgt_txt}) "
                                  f"or the stop ({plan['stop_price']:g}).")
            else:
                plan['reason'] = (f"Hold date is {when}. Sell earlier only at the stop ({plan['stop_price']:g}), "
                                  f"or after it shoots past the target ({tgt_txt}).")
            if k_now < 2:
                plan['reason'] += f" Sellable from {_nice(date_of(2))} (T+2)."
    plan['events'] = ev
    return plan


# ------------------------------------------------------------------------- #
# Plans for a list of holdings
# ------------------------------------------------------------------------- #
def plans_for(engine, positions: list, user_id: int | None = None, now: datetime | None = None,
              rows: dict | None = None, tags: dict | None = None) -> dict:
    """{ticker: plan} for `positions` ([{ticker, buy_price, purchase_date, ...}]).
    `tags` ({ticker: REVERSAL / RADAR / OWN}) fixes a holding's type instead of
    looking it up — the robot trader stores the type when it buys."""
    ensure_tables(engine)
    pos = []
    for p in positions:
        try:
            d = str(p['purchase_date'])[:10]
            datetime.strptime(d, '%Y-%m-%d')
            if float(p['buy_price']) > 0:
                pos.append({**p, 'ticker': str(p['ticker']), 'purchase_date': d})
        except (KeyError, TypeError, ValueError):
            continue
    if not pos:
        return {}
    as_of, day_final = _latest(engine)
    if not as_of:
        return {}
    first = min(p['purchase_date'] for p in pos)
    start = (datetime.strptime(min(first, as_of), '%Y-%m-%d') - timedelta(days=75)).strftime('%Y-%m-%d')
    bars = _load_bars(engine, sorted({p['ticker'] for p in pos}), start)
    light, redrun, light_final = _light_maps(engine, start)
    # Today's close rules need today's FINAL light. Until it lands, today stays open.
    day_done = bool(day_final and light_final.get(as_of))
    tags = {**_tags(engine, pos), **{k: v for k, v in (tags or {}).items() if v in _SETUP_LABEL}}
    if rows is None:
        rows = _plan_rows(engine, user_id) if user_id is not None else {}
    today = _today(now)

    out = {}
    for p in pos:
        sess = _sessions(engine, p['purchase_date'], as_of)
        plan = replay(p, bars.get(p['ticker']), sess, light, redrun, as_of, day_done, tags[p['ticker']])
        row = rows.get((user_id, p['ticker'])) if user_id is not None else None
        my = (row or {}).get('my_date')
        if my:
            plan['my_date'] = my
            plan['my_due'] = today >= my
            try:
                plan['my_days_left'] = (datetime.strptime(my, '%Y-%m-%d')
                                        - datetime.strptime(today, '%Y-%m-%d')).days
            except ValueError:
                plan['my_days_left'] = None
        out[p['ticker']] = plan
    return out


def _mine_text(plan: dict) -> str:
    out = f"The sell date you set ({_nice(plan['my_date'])}) is here."
    if plan['status'] == 'SELL':
        return out + " The plan also says sell."
    if plan['status'] == 'HOLD' and plan.get('hold_until'):
        return out + f" The plan's own hold date is {_nice(plan['hold_until'])}."
    return out


def alert_for(plan: dict) -> dict | None:
    """The dashboard banner entry for a plan, or None when nothing needs doing."""
    if plan['status'] == 'SELL' and plan['fresh']:
        code = plan['code']
        return {'type': code, 'urgency': 'CRITICAL' if code == 'STOP' else 'HIGH',
                'action': 'SELL — TAKE PROFIT' if code in ('TARGET', 'TARGET_DONE') else 'SELL',
                'reason': plan['reason']}
    if plan['status'] == 'DECIDE':
        return {'type': 'DATE_TODAY', 'urgency': 'HIGH' if plan['decide'] == 'sell' else 'MEDIUM',
                'action': 'SELL BEFORE CLOSE' if plan['decide'] == 'sell' else 'CHECK AT CLOSE',
                'reason': plan['reason']}
    if plan['status'] == 'TARGET':
        return {'type': 'TARGET_REACHED', 'urgency': 'MEDIUM', 'action': 'SELL ON FIRST DOWN DAY',
                'reason': plan['reason']}
    if plan.get('my_due'):
        return {'type': 'MY_DATE', 'urgency': 'MEDIUM', 'action': 'YOUR SELL DATE',
                'reason': _mine_text(plan)}
    return None


# ------------------------------------------------------------------------- #
# Emails — once per event
# ------------------------------------------------------------------------- #
def _events(plan: dict, minute: int) -> list:
    """[(key, event date, tone, headline, detail)] this plan could email about."""
    ev = []
    if plan['ended']:
        d = plan['ended']['date']
        ev.append((f"end:{plan['code']}:{d}", d, 'sell', plan['label'], plan['reason']))
    else:
        if plan['armed_on']:
            ev.append((f"armed:{plan['armed_on']}", plan['armed_on'], 'warn', 'TARGET REACHED', plan['reason']))
        if plan['code'] == 'DATE_TODAY' and minute >= market_clock.closing_call_min():
            sell = plan['decide'] == 'sell'
            ev.append((f"due:{plan['as_of']}", plan['as_of'], 'sell' if sell else 'info',
                       'SELL BEFORE THE CLOSE' if sell else 'HOLD DATE MOVING', plan['reason']))
        moves = [e for e in plan['events'] if 'moved to' in e['text']]
        if moves:
            m = moves[-1]
            ev.append((f"ext:{m['date']}", m['date'], 'info', 'HOLD DATE MOVED',
                       f"Still strong on its hold date. New hold date: {_nice(plan['hold_until'])}."))
    if plan.get('my_due'):
        ev.append((f"mine:{plan['my_date']}", plan['my_date'], 'mine', 'YOUR SELL DATE', _mine_text(plan)))
    return ev


def build_email(items: list, as_of: str) -> tuple:
    """(subject, html, text). items: [{ticker, tone, headline, detail, price, pl_pct, plan}]."""
    app_url = os.environ.get('APP_URL', 'https://dse-sniper.maksudul.com').rstrip('/')
    items = sorted(items, key=lambda i: ('sell', 'mine', 'warn', 'info').index(i['tone']))   # most urgent first
    sells = [i['ticker'] for i in items if i['tone'] == 'sell']
    mine = [i['ticker'] for i in items if i['tone'] == 'mine']
    warn = [i['ticker'] for i in items if i['tone'] == 'warn']
    if sells:
        subject = f"🔴 Sell plan — SELL {', '.join(dict.fromkeys(sells))}"
        color, head = '#dc2626', 'Time to sell'
    elif mine:
        subject = f"🔔 Your sell date is here — {', '.join(dict.fromkeys(mine))}"
        color, head = '#7c3aed', 'Your sell date is here'
    elif warn:
        subject = f"🎯 Target reached — {', '.join(dict.fromkeys(warn))}"
        color, head = '#d97706', 'Target reached'
    else:
        subject = f"⏳ Hold date moved — {', '.join(dict.fromkeys(i['ticker'] for i in items))}"
        color, head = '#059669', 'Hold date moved'
    tone_col = {'sell': '#dc2626', 'mine': '#7c3aed', 'warn': '#d97706', 'info': '#059669'}
    rows, t = [], [f"DSE Sniper - Sell plan ({_nice(as_of)})", '']
    for i in items:
        p = i['plan']
        tgt = f"{p['target_price']:g}" if p['target_price'] is not None else '—'
        line = (f"Target {tgt} · Stop {p['stop_price']:g} · Hold until {_nice(p['hold_until'])}"
                if not p['ended'] else f"Bought {_nice(i['buy_date'])} at {i['buy_price']:g}")
        pl = f"{i['pl_pct']:+.1f}%" if i['pl_pct'] is not None else '—'
        rows.append(f"""
<tr><td style="padding:12px;border-bottom:1px solid #e5e7eb">
  <div style="font-size:17px;font-weight:800;color:#111827">{_html.escape(i['ticker'])}
    <span style="font-weight:400;color:#6b7280;font-size:13px">{i['price']:g} Tk · {pl}</span>
    <span style="background:{tone_col[i['tone']]};color:#fff;font-size:11px;padding:2px 8px;border-radius:4px;margin-left:6px">{_html.escape(i['headline'])}</span>
  </div>
  <div style="font-size:13px;color:#374151;margin-top:3px">{_html.escape(i['detail'])}</div>
  <div style="font-size:12px;color:#6b7280;margin-top:3px">{_html.escape(line)}</div>
</td></tr>""")
        t += [f"{i['ticker']}  {i['price']:g} Tk  {pl}  [{i['headline']}]", f"   {i['detail']}", f"   {line}"]
    html = f"""<div style="font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;max-width:580px;margin:0 auto;color:#111827">
<div style="background:{color};color:#fff;padding:14px 16px;border-radius:8px 8px 0 0">
  <div style="font-size:12px;opacity:.9">DSE Sniper · Sell plan · prices as of {_html.escape(_nice(as_of))}</div>
  <div style="font-size:19px;font-weight:700;margin-top:2px">{_html.escape(head)}</div>
</div>
<div style="border:1px solid #e5e7eb;border-top:0;border-radius:0 0 8px 8px;padding:14px 16px">
  <table style="width:100%;border-collapse:collapse;border:1px solid #e5e7eb">{''.join(rows)}</table>
  <p style="margin:12px 0 0;font-size:12px;color:#6b7280">Best time to sell: {market_clock.window_text()}, or the next morning. Mark it sold on the dashboard so the plan stops tracking it.</p>
  <p style="margin:14px 0 0"><a href="{app_url}/" style="background:#111827;color:#fff;text-decoration:none;padding:8px 14px;border-radius:6px;font-size:13px">Open my holdings</a></p>
  <p style="margin:12px 0 0;font-size:11px;color:#9ca3af">Not financial advice — a tested plan, not a guarantee.</p>
</div></div>"""
    t += ['', f"{app_url}/"]
    return subject, html, '\n'.join(t)


def _recipient(user: dict | None) -> str | None:
    if not user:
        return None
    owner_to = os.environ.get('RADAR_EMAIL_TO')
    if user.get('is_admin') and owner_to:
        return owner_to
    email = str(user.get('email') or '')
    return email if '@' in email else None


def process_alerts(engine, now: datetime | None = None, dry_run: bool = False) -> dict:
    """Called after every scheduled scrape: email each owner the sell-plan
    events they have not been told about yet. One email per owner per scan."""
    from src import radar_notifier
    ensure_tables(engine)
    now = now or datetime.now(BD_TZ)
    today, minute = now.strftime('%Y-%m-%d'), now.hour * 60 + now.minute
    try:
        port = pd.read_sql_query(text(
            "SELECT user_id, ticker, buy_price, quantity, purchase_date FROM portfolio"), engine)
    except Exception as e:
        return {'action': 'skip', 'why': f'no portfolio table: {e}'}
    if port.empty:
        return {'action': 'none', 'holdings': 0}
    try:
        users = pd.read_sql_query(text("SELECT id, email, is_admin FROM users"), engine)
        users = {int(r.id): {'email': r.email, 'is_admin': bool(r.is_admin)} for r in users.itertuples(index=False)}
    except Exception:
        users = {}
    all_rows = _plan_rows(engine)
    sent_mails, told = 0, []
    for uid, g in port.groupby('user_id'):
        uid = int(uid)
        positions = g.to_dict('records')
        rows = {k: v for k, v in all_rows.items() if k[0] == uid}
        plans = plans_for(engine, positions, user_id=uid, now=now, rows=rows)
        items, marks = [], {}
        for p in positions:
            tk, buy_date = str(p['ticker']), str(p['purchase_date'])[:10]
            plan = plans.get(tk)
            if not plan:
                continue
            row = rows.get((uid, tk))
            first_sight = row is None or row.get('purchase_date') != buy_date
            sent = {} if first_sight else dict(row['notified'])
            if first_sight and row:                 # averaged in: keep the owner's own-date state
                sent = {k: v for k, v in row['notified'].items() if k.startswith('mine:')}
            dirty = first_sight
            for key, ev_date, tone, headline, detail in _events(plan, minute):
                rec = sent.get(key)
                if rec and (rec.get('ok') or rec.get('n', 0) >= MAX_TRIES):
                    continue
                # A holding the app has never seen: its old events are history, not news.
                if first_sight and tone != 'mine' and ev_date < today:
                    sent[key] = {'at': now.isoformat(timespec='seconds'), 'ok': True, 'silent': True}
                    continue
                # The closing call already said it; the close confirmed it.
                due = sent.get(f"due:{ev_date}") or {}
                if due.get('ok') and ((key.startswith('end:DATE:') and due.get('v') == 'sell')
                                      or (key.startswith('ext:') and due.get('v') == 'extend')):
                    sent[key] = {'at': now.isoformat(timespec='seconds'), 'ok': True, 'silent': True}
                    dirty = True
                    continue
                price = plan.get('last_price')
                items.append({'ticker': tk, 'tone': tone, 'headline': headline, 'detail': detail,
                              'price': price if price is not None else float(p['buy_price']),
                              'pl_pct': plan.get('pl_pct'), 'plan': plan, 'key': key,
                              'buy_date': buy_date, 'buy_price': float(p['buy_price']),
                              'v': plan.get('decide')})
            marks[tk] = (buy_date, (row or {}).get('my_date'), sent, dirty)

        ok, err = True, None
        if items and not dry_run:
            to = _recipient(users.get(uid))
            subject, html, text_body = build_email(items, plans[items[0]['ticker']]['as_of'])
            if to and os.environ.get('RESEND_API_KEY'):
                ok, err = radar_notifier.send_email(subject, html, text_body, to=to)
                final_try = False
            else:
                ok, err, final_try = False, 'email not configured for this user', True
            radar_notifier.ensure_tables(engine)
            radar_notifier._log_alert(engine, today, 'sellplan', None, [i['ticker'] for i in items],
                                      subject, ok, err)
            if ok:
                sent_mails += 1
                logger.info(f"sell plan email sent (user {uid}): {subject}")
            else:
                logger.warning(f"sell plan email not sent (user {uid}): {err}")
            for i in items:
                buy_date, my, sent, _d = marks[i['ticker']]
                rec = sent.get(i['key']) or {}
                n = MAX_TRIES if (not ok and final_try) else rec.get('n', 0) + 1
                sent[i['key']] = {'at': now.isoformat(timespec='seconds'), 'ok': bool(ok), 'n': n}
                if i['key'].startswith('due:'):
                    sent[i['key']]['v'] = i['v']
                marks[i['ticker']] = (buy_date, my, sent, True)
            told += [f"{i['ticker']}:{i['key'].split(':')[0]}" for i in items]
        elif items:
            told += [f"{i['ticker']}:{i['key'].split(':')[0]} (dry run)" for i in items]
        if not dry_run:
            for tk, (buy_date, my, sent, dirty) in marks.items():
                if dirty:
                    _save_row(engine, uid, tk, buy_date, my, sent)
    return {'action': 'sent' if sent_mails else 'none', 'emails': sent_mails,
            'events': told, 'holdings': int(len(port))}


if __name__ == '__main__':                      # python -m src.exit_planner  -> print every plan
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from src.db_manager import DatabaseManager
    logging.basicConfig(level=logging.WARNING)
    _db = DatabaseManager()
    try:
        sync_light(_db.engine)
        _port = pd.read_sql_query(text("SELECT * FROM portfolio"), _db.engine)
        for _uid, _g in _port.groupby('user_id'):
            for _tk, _pl in plans_for(_db.engine, _g.to_dict('records'), user_id=int(_uid)).items():
                print(f"{_tk:12s} {_pl['setup']:8s} {_pl['label']:22s} target {_pl['target_price']} "
                      f"stop {_pl['stop_price']} until {_pl['hold_until']} | {_pl['reason']}")
    finally:
        _db.close()
