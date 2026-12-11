"""Robot trader — a paper account that trades the app's own advice.

It starts with 20,000 Tk of pretend money and uses real DSE prices. Nothing in
this file places an order. It exists so the owner can WATCH the app's rules
being followed, day after day, and see what they really do to the money.

Once a market day, at the closing call — the first scan in the last half hour
of trading (~1:50 PM; src/market_clock.py), the same scan the Buy Radar email
calls "the list to act on":

  SELL   every holding whose sell plan (src/exit_planner.py) says sell: stop,
         hold date, target, or 10 RED market days. The stop is also checked on
         every 8-minute scan, and a plan that ended at yesterday's close is
         sold at the first scan of the next session.
  BUY    from the Buy Radar list (src/opportunity_engine.py), best first, on
         GREEN days only, one equal slot each.

What is tested (docs/BUY_RADAR.md): the buy list, the market light, the sell
plan, and 1% round-trip costs. What is NOT tested and is only housekeeping:
at most MAX_NEW_PER_DAY new buys a day (spreads the entry dates) and at most
MAX_PER_SECTOR holdings in one sector (the Radar's own "one sector" warning,
turned into a rule).

Fills are the last traded price at the scan. A stock bought on day D can be
sold from D+2 (T+2). State lives in SQLite (robot_*); every write is guarded,
so a restart or a repeated scan can never trade twice.
"""
from __future__ import annotations

import json
import logging
import math
import threading
from collections import Counter
from datetime import datetime, timedelta

import pandas as pd
import pytz
from sqlalchemy import bindparam, text

from src import exit_planner, market_clock

logger = logging.getLogger(__name__)

BD_TZ = pytz.timezone('Asia/Dhaka')

# ---- the robot's rules ---------------------------------------------------- #
START_CASH = 20_000.0
SLOTS = 10                 # equal slots: each buy is 1/10 of what the account is worth
MAX_NEW_PER_DAY = 3        # housekeeping (not backtested): spread the entry dates
MAX_PER_SECTOR = 3         # housekeeping (not backtested): the Radar's one-sector warning
FEE = 0.005                # per side: 0.4% commission + 0.1% slippage = the 1% round trip in every backtest
MIN_FILL = 0.5             # skip a buy that cannot fill at least half a slot

SELL_LABEL = {'STOP': 'Stop hit', 'TARGET': 'Target hit', 'TARGET_DONE': 'Target done',
              'DATE': 'Hold date reached', 'MARKET': 'Market stayed RED'}
_LIGHT_WORD = {'GREEN': 'buying is on', 'AMBER': 'no new buys (picks lost a little on days like this)',
               'RED': 'no new buys (even the best picks lost money on days like this)'}

_INT_COLS = ('id', 'qty', 'list_pos', 'list_size', 'sessions_held')

_LOCK = threading.Lock()
_READY = False


# ------------------------------------------------------------------------- #
# Small helpers
# ------------------------------------------------------------------------- #
def _stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(BD_TZ)).isoformat(timespec='seconds')


def _tk(n: float) -> str:
    return f"{n:,.0f} Tk"


def _circuit(prev_close: float) -> float:
    """DSE daily price limit for a stock, by its previous close (approximate bands)."""
    for top, lim in ((200, .10), (500, .0875), (1000, .075), (2000, .0625), (5000, .05)):
        if prev_close <= top:
            return lim
    return .0375


def _clean(x, nd=2):
    if x is None:
        return None
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if (math.isnan(x) or math.isinf(x)) else round(x, nd)


# ------------------------------------------------------------------------- #
# Storage
# ------------------------------------------------------------------------- #
def ensure_tables(engine) -> None:
    global _READY
    if _READY:
        return
    with engine.begin() as cx:
        cx.execute(text("""CREATE TABLE IF NOT EXISTS robot_account (
            id INTEGER PRIMARY KEY, start_cash REAL NOT NULL, cash REAL NOT NULL,
            started_on TEXT NOT NULL, created_at TEXT, updated_at TEXT)"""))
        # One row per round trip: OPEN while held, CLOSED once sold.
        cx.execute(text("""CREATE TABLE IF NOT EXISTS robot_positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT NOT NULL, sector TEXT, setup TEXT, tag TEXT,
            qty INTEGER NOT NULL, buy_price REAL NOT NULL, buy_date TEXT NOT NULL, buy_time TEXT,
            buy_fee REAL NOT NULL, buy_cost REAL NOT NULL,
            list_pos INTEGER, list_size INTEGER, score REAL, win_pct REAL, light TEXT, why TEXT, caution TEXT,
            status TEXT NOT NULL DEFAULT 'OPEN',
            sell_price REAL, sell_date TEXT, sell_time TEXT, sell_fee REAL, proceeds REAL,
            sell_code TEXT, sell_reason TEXT, pnl REAL, pnl_pct REAL, sessions_held INTEGER)"""))
        # One row per market day: the account at that day's (latest) prices + the day's flags.
        cx.execute(text("""CREATE TABLE IF NOT EXISTS robot_days (
            date TEXT PRIMARY KEY, light TEXT, cash REAL, holdings REAL, equity REAL, n_positions INTEGER,
            market REAL, is_final INTEGER DEFAULT 0, state TEXT, updated_at TEXT)"""))
        # The diary: everything the robot did, and why, in plain words.
        cx.execute(text("""CREATE TABLE IF NOT EXISTS robot_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL, time TEXT, kind TEXT NOT NULL,
            ticker TEXT, text TEXT NOT NULL, detail TEXT)"""))
    _READY = True


def _log(cx, day: str, clock: str, kind: str, ticker: str | None, msg: str, detail: dict | None = None) -> None:
    cx.execute(text("INSERT INTO robot_log (date, time, kind, ticker, text, detail) VALUES (:d, :t, :k, :tk, :x, :j)"),
               {'d': day, 't': clock, 'k': kind, 'tk': ticker, 'x': msg,
                'j': json.dumps(detail) if detail else None})


def account(engine, now: datetime | None = None) -> dict:
    """The robot's account. Created (with START_CASH) the first time it is asked for."""
    ensure_tables(engine)
    with engine.connect() as cx:                            # the usual case: a plain read
        row = cx.execute(text(
            "SELECT start_cash, cash, started_on, created_at FROM robot_account WHERE id = 1")).fetchone()
    if row is not None:
        return {'start_cash': float(row[0]), 'cash': float(row[1]), 'started_on': str(row[2])[:10],
                'created_at': row[3]}
    now = now or datetime.now(BD_TZ)
    with engine.begin() as cx:
        made = cx.execute(text(
            "INSERT OR IGNORE INTO robot_account (id, start_cash, cash, started_on, created_at, updated_at) "
            "VALUES (1, :s, :s, :d, :t, :t)"),
            {'s': START_CASH, 'd': now.strftime('%Y-%m-%d'), 't': _stamp(now)})
        if made.rowcount == 1:
            _log(cx, now.strftime('%Y-%m-%d'), now.strftime('%H:%M'), 'START', None,
                 f"Robot switched on with {_tk(START_CASH)} of pretend money. It decides once a market day, "
                 f"at the closing call (about {market_clock.call_text(now)}).")
            logger.info(f"robot trader: account created with {START_CASH:,.0f} Tk")
        row = cx.execute(text(
            "SELECT start_cash, cash, started_on, created_at FROM robot_account WHERE id = 1")).fetchone()
    return {'start_cash': float(row[0]), 'cash': float(row[1]), 'started_on': str(row[2])[:10],
            'created_at': row[3]}


def reset(engine, cash: float = START_CASH) -> None:
    """Wipe the robot and start again (tests / an explicit owner request only)."""
    global START_CASH
    ensure_tables(engine)
    with engine.begin() as cx:
        for tb in ('robot_account', 'robot_positions', 'robot_days', 'robot_log'):
            cx.execute(text(f"DELETE FROM {tb}"))
    START_CASH = float(cash)


def _positions(engine, status: str = 'OPEN') -> list:
    df = pd.read_sql_query(text(
        "SELECT * FROM robot_positions WHERE status = :s ORDER BY "
        + ("buy_date, id" if status == 'OPEN' else "sell_date DESC, id DESC")), engine, params={'s': status})
    out = []
    for r in df.to_dict('records'):
        try:
            r['why'] = json.loads(r['why']) if isinstance(r.get('why'), str) and r['why'] else []
        except ValueError:
            r['why'] = []
        for k, v in list(r.items()):                       # NaN -> None, numpy -> plain Python
            if v is None or isinstance(v, (str, list)):
                continue
            if isinstance(v, float) and math.isnan(v):
                r[k] = None
            elif k in _INT_COLS:
                r[k] = int(v)
            elif hasattr(v, 'item'):
                r[k] = v.item()
        r['buy_date'] = str(r['buy_date'])[:10]
        out.append(r)
    return out


def _load_day(engine, day: str) -> dict:
    with engine.begin() as cx:
        row = cx.execute(text("SELECT state FROM robot_days WHERE date = :d"), {'d': day}).fetchone()
    try:
        st = json.loads(row[0]) if row and row[0] else {}
    except ValueError:
        st = {}
    st.setdefault('buy_round', False)     # today's one buy decision has been made
    st.setdefault('sold', [])             # tickers sold today (never re-bought the same day)
    st.setdefault('noted', [])            # one-off diary notes already written today
    return st


def _put_day(engine, day: str, **cols) -> None:
    """Insert-or-update one robot_days row; only the given columns change."""
    cols['updated_at'] = _stamp()
    if 'state' in cols and not isinstance(cols['state'], str):
        cols['state'] = json.dumps(cols['state'])
    sets = ', '.join(f"{k} = :{k}" for k in cols)
    with engine.begin() as cx:
        cx.execute(text("INSERT OR IGNORE INTO robot_days (date) VALUES (:d)"), {'d': day})
        cx.execute(text(f"UPDATE robot_days SET {sets} WHERE date = :d"), {**cols, 'd': day})


# ------------------------------------------------------------------------- #
# Prices
# ------------------------------------------------------------------------- #
def _bars(engine, tickers, as_of: str) -> dict:
    """ticker -> latest price facts as of `as_of` (raw prices, not back-adjusted)."""
    tickers = sorted({str(t) for t in tickers})
    if not tickers or not as_of:
        return {}
    start = (datetime.strptime(as_of, '%Y-%m-%d') - timedelta(days=30)).strftime('%Y-%m-%d')
    df = pd.read_sql_query(
        text("SELECT ticker, date, low, close, volume FROM stock_data WHERE ticker IN :tks "
             "AND date >= :a AND date <= :b AND close > 0 ORDER BY ticker, date")
        .bindparams(bindparam('tks', expanding=True)), engine,
        params={'tks': tickers, 'a': start, 'b': as_of + '~'})
    out = {}
    if df.empty:
        return out
    df['date'] = df['date'].astype(str).str[:10]
    for tk, g in df.groupby('ticker', sort=False):
        g = g.drop_duplicates('date', keep='last')
        last = g.iloc[-1]
        today = bool(last['date'] == as_of)
        prev = g[g['date'] < as_of]
        prev_close = float(prev['close'].iloc[-1]) if len(prev) else None
        price = float(last['close'])
        vol = float(last['volume']) if today and pd.notna(last['volume']) else 0.0
        low = float(last['low']) if today and pd.notna(last['low']) else None
        out[str(tk)] = {
            'price': price, 'today': today, 'volume': vol, 'low': low, 'prev_close': prev_close,
            'day_pct': round((price / prev_close - 1.0) * 100.0, 2) if (today and prev_close) else None,
        }
    return out


def _locked_down(b: dict) -> bool:
    """Sitting on its lower price limit: sellers queue, nobody buys — an order would not fill."""
    prev, low = b.get('prev_close'), b.get('low')
    if not prev or low is None:
        return False
    floor = prev * (1.0 - _circuit(prev))
    return abs(b['price'] - floor) <= 0.11 and b['price'] <= low + 1e-9


def _market_level(engine, day: str) -> float | None:
    """Average-DSE-stock index (first robot day = 100): the yardstick on the page."""
    with engine.begin() as cx:
        prev = cx.execute(text("SELECT date, market FROM robot_days WHERE date < :d AND market IS NOT NULL "
                               "ORDER BY date DESC LIMIT 1"), {'d': day}).fetchone()
    if prev is None:
        return 100.0
    df = pd.read_sql_query(text(
        "SELECT a.close AS c1, b.close AS c0 FROM stock_data a JOIN stock_data b ON a.ticker = b.ticker "
        "WHERE a.date = :d AND b.date = :p AND a.close > 0 AND b.close > 0"),
        engine, params={'d': day, 'p': str(prev[0])[:10]})
    if len(df) < 30:
        return float(prev[1])
    # Clip like opp_features' equal-weight index: a bonus/split gap is not a market move.
    r = (df['c1'].astype(float) / df['c0'].astype(float) - 1.0).clip(-0.20, 0.20)
    return float(prev[1]) * (1.0 + float(r.mean()))


# ------------------------------------------------------------------------- #
# The sell plan, per holding
# ------------------------------------------------------------------------- #
def _plans(engine, opens: list) -> dict:
    if not opens:
        return {}
    return exit_planner.plans_for(
        engine,
        [{'ticker': p['ticker'], 'buy_price': p['buy_price'], 'purchase_date': p['buy_date']} for p in opens],
        tags={p['ticker']: (p.get('tag') or 'RADAR') for p in opens})


def _mult(p: dict, plan: dict | None) -> float:
    """Shares now per share bought. A bonus/split since the buy lowers the price
    and raises the share count; the sell plan already rescales the buy price."""
    if plan and plan.get('price_adjusted') and plan.get('basis_price'):
        return float(p['buy_price']) / float(plan['basis_price'])
    return 1.0


def _sell_signal(plan: dict, closing: bool):
    """(code, reason) when the plan says sell NOW, else None."""
    if int(plan.get('sessions_held') or 0) < 2:            # T+2: not sellable yet
        return None
    if plan['status'] == 'SELL':
        code = (plan.get('ended') or {}).get('code') or plan['code']
        ev = plan.get('events') or []
        return code, (ev[-1]['text'] if ev else plan['reason'])
    if closing:
        if plan['status'] == 'DECIDE' and plan.get('decide') == 'sell':
            return 'DATE', plan['reason']
        if plan['status'] == 'TARGET' and plan.get('falling'):
            return 'TARGET_DONE', ("It closed above its target earlier and is lower today — "
                                   "the plan takes the profit on the first down day.")
    return None


# ------------------------------------------------------------------------- #
# Orders (paper)
# ------------------------------------------------------------------------- #
def _sell(engine, p: dict, price: float, mult: float, code: str, reason: str,
          day: str, clock: str, sessions: int) -> dict | None:
    shares = p['qty'] * mult
    gross = shares * price
    fee = gross * FEE
    proceeds = gross - fee
    pnl = proceeds - float(p['buy_cost'])
    pnl_pct = pnl / float(p['buy_cost']) * 100.0
    label = SELL_LABEL.get(code, 'Sold')
    msg = (f"Sold {p['qty']} {p['ticker']} at {price:g} — {label.lower()}. "
           f"{'Profit' if pnl >= 0 else 'Loss'} {_tk(abs(pnl))} ({pnl_pct:+.1f}%) after costs, "
           f"held {sessions} sessions. {reason}")
    with engine.begin() as cx:
        done = cx.execute(text(
            "UPDATE robot_positions SET status = 'CLOSED', sell_price = :px, sell_date = :d, sell_time = :t, "
            "sell_fee = :fee, proceeds = :pr, sell_code = :code, sell_reason = :why, pnl = :pnl, "
            "pnl_pct = :pct, sessions_held = :n WHERE id = :id AND status = 'OPEN'"),
            {'px': price, 'd': day, 't': clock, 'fee': fee, 'pr': proceeds, 'code': code, 'why': reason,
             'pnl': pnl, 'pct': pnl_pct, 'n': sessions, 'id': p['id']})
        if done.rowcount != 1:                              # already sold by another run
            return None
        cx.execute(text("UPDATE robot_account SET cash = cash + :x, updated_at = :t WHERE id = 1"),
                   {'x': proceeds, 't': _stamp()})
        _log(cx, day, clock, 'SELL', p['ticker'], msg,
             {'code': code, 'price': price, 'qty': p['qty'], 'pnl': round(pnl, 2), 'pnl_pct': round(pnl_pct, 2)})
    logger.info(f"robot trader: {msg}")
    return {'ticker': p['ticker'], 'price': price, 'pnl': round(pnl, 2), 'pnl_pct': round(pnl_pct, 2), 'code': code}


def _buy(engine, b: dict, day: str, clock: str, light: str, tag: str) -> bool:
    kind_stop = exit_planner.STOP_BOUNCE if tag == 'REVERSAL' else exit_planner.STOP_TREND
    hold = exit_planner.HOLD_BOUNCE if tag == 'REVERSAL' else exit_planner.HOLD_TREND
    stop = exit_planner._tick_down(b['price'] * (1 - kind_stop / 100.0))
    until = exit_planner._add_sessions(day, hold)
    msg = (f"Bought {b['qty']} {b['ticker']} at {b['price']:g} = {_tk(b['cost'])} with costs. "
           f"#{b['pos']} of {b['list_size']} on today's buy list · score {b['score']:.0f} · "
           f"win chance {b['win_pct']:.0f}%. Plan: stop {stop:g}, hold to {exit_planner._nice(until)}.")
    with engine.begin() as cx:
        made = cx.execute(text(
            "INSERT INTO robot_positions (ticker, sector, setup, tag, qty, buy_price, buy_date, buy_time, "
            "buy_fee, buy_cost, list_pos, list_size, score, win_pct, light, why, caution, status) "
            "SELECT :tk, :sec, :setup, :tag, :qty, :px, :d, :t, :fee, :cost, :pos, :n, :score, :win, :light, "
            ":why, :caution, 'OPEN' WHERE NOT EXISTS "
            "(SELECT 1 FROM robot_positions WHERE ticker = :tk AND status = 'OPEN')"),
            {'tk': b['ticker'], 'sec': b.get('sector'), 'setup': b.get('setup'), 'tag': tag, 'qty': b['qty'],
             'px': b['price'], 'd': day, 't': clock, 'fee': b['fee'], 'cost': b['cost'], 'pos': b['pos'],
             'n': b['list_size'], 'score': b['score'], 'win': b['win_pct'], 'light': light,
             'why': json.dumps(b.get('why') or []), 'caution': b.get('caution')})
        if made.rowcount != 1:
            return False
        paid = cx.execute(text("UPDATE robot_account SET cash = cash - :c, updated_at = :t "
                               "WHERE id = 1 AND cash >= :c"), {'c': b['cost'], 't': _stamp()})
        if paid.rowcount != 1:
            raise RuntimeError(f"robot: not enough cash for {b['ticker']}")     # rolls the insert back
        _log(cx, day, clock, 'BUY', b['ticker'], msg,
             {'price': b['price'], 'qty': b['qty'], 'cost': round(b['cost'], 2), 'pos': b['pos'],
              'score': b['score'], 'win_pct': b['win_pct'], 'setup': b.get('setup'), 'why': b.get('why') or []})
    logger.info(f"robot trader: {msg}")
    return True


def _choose_buys(picks: list, opens: list, blocked: set, cash: float, equity: float, bars: dict) -> tuple:
    """Walk the buy list from the top. Returns (buys, skips, left): what to buy,
    what was passed over and why, and names never reached (no slot / daily cap)."""
    slot = equity / SLOTS
    free = SLOTS - len(opens)
    held = {p['ticker'] for p in opens}
    sec = Counter((p.get('sector') or 'Unknown') for p in opens)
    buys, skips, left = [], [], []
    for p in picks:
        tk = p['ticker']
        if tk in held:
            skips.append({'ticker': tk, 'why': 'already holding it'})
            continue
        if tk in blocked:
            skips.append({'ticker': tk, 'why': 'sold it today'})
            continue
        if free <= 0 or len(buys) >= MAX_NEW_PER_DAY:
            left.append(tk)
            continue
        sector = p.get('sector') or 'Unknown'
        if sec[sector] >= MAX_PER_SECTOR:
            skips.append({'ticker': tk, 'why': f"already holding {MAX_PER_SECTOR} {sector} stocks"})
            continue
        b = bars.get(tk)
        if not b or not b['today'] or b['volume'] <= 0:
            skips.append({'ticker': tk, 'why': 'it has not traded today'})
            continue
        price = b['price']
        per_share = price * (1 + FEE)
        qty = int(min(slot, cash) // per_share)
        if qty < 1 or qty * price < MIN_FILL * slot:
            skips.append({'ticker': tk, 'why': (f"one share ({price:g} Tk) costs more than one slot"
                                                if per_share > slot else 'not enough cash left')})
            continue
        cost = qty * per_share
        cash -= cost
        free -= 1
        sec[sector] += 1
        held.add(tk)
        buys.append({'ticker': tk, 'sector': p.get('sector'), 'setup': p.get('setup'), 'price': price,
                     'qty': qty, 'fee': qty * price * FEE, 'cost': cost, 'pos': int(p.get('pos') or p.get('rank') or 0),
                     'list_size': len(picks), 'score': float(p.get('score') or 0),
                     'win_pct': float(p.get('win_pct') or 0), 'why': (p.get('why') or [])[:4],
                     'caution': p.get('caution')})
    return buys, skips, left


def _value(opens: list, bars: dict, plans: dict) -> float:
    total = 0.0
    for p in opens:
        b = bars.get(p['ticker'])
        total += p['qty'] * _mult(p, plans.get(p['ticker'])) * (b['price'] if b else float(p['buy_price']))
    return total


# ------------------------------------------------------------------------- #
# One scan
# ------------------------------------------------------------------------- #
def step(engine, result: dict | None, now: datetime | None = None, is_final: bool = False,
         force_close: bool = False) -> dict:
    """Called after every scheduled scrape with the fresh Buy Radar scan.
    `force_close` treats final prices as a live closing call (tests / replays)."""
    with _LOCK:
        return _step(engine, result, now, is_final, force_close)


def _step(engine, result, now, is_final, force_close) -> dict:
    now = now or datetime.now(BD_TZ)
    today, clock, minute = now.strftime('%Y-%m-%d'), now.strftime('%H:%M'), now.hour * 60 + now.minute
    acct = account(engine, now)
    if not result or result.get('error') or not result.get('light'):
        return {'action': 'skip', 'why': 'no radar result'}
    as_of = result.get('as_of')
    if as_of != today:
        return {'action': 'skip', 'why': f"latest data is {as_of}, not today"}
    light = result['light']['state']
    plan_day, plan_final = exit_planner._latest(engine)
    day_closed = bool(is_final or (plan_final and plan_day == as_of))
    live = not day_closed                 # prices still moving -> an order could fill
    closing = live and minute >= market_clock.closing_call_min(now)
    if force_close:
        live = closing = True

    st = _load_day(engine, today)
    noted = set(st['noted'])
    opens = _positions(engine)
    picks = [p for p in (result.get('picks') or []) if p.get('verdict') == 'BUY'] \
        if (light == 'GREEN' and result.get('verdict') == 'BUY') else []
    bars = _bars(engine, [p['ticker'] for p in opens] + [p['ticker'] for p in picks], as_of)
    plans = _plans(engine, opens)
    out = {'action': 'none', 'light': light, 'sold': [], 'bought': [], 'held': len(opens)}

    def note(key: str, kind: str, ticker, msg: str) -> None:
        if key in noted:
            return
        noted.add(key)
        with engine.begin() as cx:
            _log(cx, today, clock, kind, ticker, msg)

    # ---- 1. sells -------------------------------------------------------- #
    if live:
        for p in opens:
            tk = p['ticker']
            plan = plans.get(tk)
            sig = _sell_signal(plan, closing) if plan else None
            if not sig:
                continue
            code, why = sig
            b = bars.get(tk)
            if not b or not b['today'] or b['volume'] <= 0:
                note(f"wait:{tk}:quiet", 'WAIT', tk,
                     f"{tk}: the plan says sell ({SELL_LABEL.get(code, code).lower()}), but it has not "
                     f"traded today. Will try again on the next scan.")
                continue
            if _locked_down(b):
                note(f"wait:{tk}:locked", 'WAIT', tk,
                     f"{tk}: the plan says sell ({SELL_LABEL.get(code, code).lower()}), but it is stuck at "
                     f"its lower price limit — no buyers. Will try again on the next scan.")
                continue
            done = _sell(engine, p, b['price'], _mult(p, plan), code, why, today, clock,
                         int(plan.get('sessions_held') or 0))
            if done:
                out['sold'].append(done)
                st['sold'] = sorted(set(st['sold']) | {tk})
        if out['sold']:
            opens = _positions(engine)

    # ---- 2. buys: once a day, at the closing call --------------------------- #
    if closing and not st['buy_round']:
        st['buy_round'] = True
        st['noted'] = sorted(noted)
        _put_day(engine, today, state=st)                   # claim the round before any order
        cash = account(engine, now)['cash']
        equity = cash + _value(opens, bars, plans)
        all_picks = result.get('picks') or []
        if light != 'GREEN':
            note('round', 'NOTE', None,
                 f"Market light is {light} — {_LIGHT_WORD[light]}. Holding {len(opens)} "
                 f"stock{'' if len(opens) == 1 else 's'}, cash {_tk(cash)}.")
        elif not picks:
            note('round', 'NOTE', None,
                 f"Light is GREEN, but no stock cleared the bar today ({len(all_picks)} on the list). "
                 f"Kept the cash: {_tk(cash)}.")
        else:
            buys, skips, left = _choose_buys(picks, opens, set(st['sold']), cash, equity, bars)
            for b in buys:
                tag = 'RADAR'
                try:                                        # a recent reversal signal -> the bounce plan
                    t = exit_planner._tags(engine, [{'ticker': b['ticker'], 'purchase_date': today}])
                    tag = 'REVERSAL' if t.get(b['ticker']) == 'REVERSAL' else 'RADAR'
                except Exception as e:
                    logger.debug(f"robot: tag lookup failed for {b['ticker']}: {e}")
                try:
                    if _buy(engine, b, today, clock, light, tag):
                        out['bought'].append({'ticker': b['ticker'], 'qty': b['qty'], 'price': b['price']})
                except Exception as e:
                    logger.error(f"robot: buy {b['ticker']} failed: {e}")
            # "Already holding it" is the normal case, not news: count it, don't list it.
            have = [s for s in skips if s['why'] == 'already holding it']
            skips = [s for s in skips if s['why'] != 'already holding it']
            with engine.begin() as cx:
                for s in skips:
                    _log(cx, today, clock, 'SKIP', s['ticker'], f"Skipped {s['ticker']}: {s['why']}.")
            n_open = len(opens) + len(out['bought'])
            why_stop = ''
            if left:
                why_stop = (f" {len(left)} more on the list not bought: "
                            + ('all slots are full.' if n_open >= SLOTS
                               else f"the robot buys at most {MAX_NEW_PER_DAY} a day."))
            note('round', 'NOTE', None,
                 f"Closing call: light GREEN, {len(picks)} on the buy list. Bought {len(out['bought'])}"
                 + (f", already holding {len(have)}" if have else '')
                 + (f", skipped {len(skips)}" if skips else '')
                 + f".{why_stop} Now holding {n_open} of {SLOTS} slots.")
            if out['bought']:
                opens = _positions(engine)
                bars = _bars(engine, [p['ticker'] for p in opens], as_of)

    # ---- 3. the day's snapshot ------------------------------------------- #
    cash = account(engine, now)['cash']
    holdings = _value(opens, bars, plans)
    equity = cash + holdings
    if day_closed and not force_close:
        late_start = str(acct.get('created_at') or '')[:10] == today and not st['buy_round']
        if not st['buy_round'] and not late_start:
            note('missed', 'NOTE', None, f"No live prices after {market_clock.call_text(now)} today, so the robot did not trade.")
        chg = (equity / acct['start_cash'] - 1.0) * 100.0
        note('eod', 'NOTE', None,
             f"Day end: worth {_tk(equity)} ({chg:+.1f}% since the start). Cash {_tk(cash)}, "
             f"shares {_tk(holdings)} in {len(opens)} stock{'' if len(opens) == 1 else 's'}.")
    st['noted'] = sorted(noted)
    _put_day(engine, today, light=light, cash=cash, holdings=holdings, equity=equity,
             n_positions=len(opens), market=_market_level(engine, today),
             is_final=1 if day_closed else 0, state=st)
    if out['sold'] or out['bought']:
        out['action'] = 'traded'
    out.update({'held': len(opens), 'equity': round(equity, 2), 'cash': round(cash, 2)})
    return out


# ------------------------------------------------------------------------- #
# The page
# ------------------------------------------------------------------------- #
def _next_move(result: dict | None, opens: list, plans: dict, bars: dict, cash: float, equity: float,
               st: dict, as_of: str | None, day_final: bool, now: datetime) -> dict:
    """What the robot would do at its next decision, judged on the prices it can see now."""
    today, minute = now.strftime('%Y-%m-%d'), now.hour * 60 + now.minute
    live = bool(as_of == today and not day_final)
    done_today = bool(st.get('buy_round')) and as_of == today
    call_min, call = market_clock.closing_call_min(now), market_clock.call_text(now)
    if live and not done_today:
        when = f"today at {call}" if minute < call_min else 'on the next scan'
    elif (as_of or '') < today and market_clock.is_trading_day(now) and minute < call_min:
        when = f"today at {call}"                          # a market day that has not opened yet
    else:
        when = f"next market day at {call}"
    light = ((result or {}).get('light') or {}).get('state')
    sells, watch = [], []
    for p in opens:
        plan = plans.get(p['ticker'])
        if not plan:
            continue
        sig = _sell_signal(plan, True)
        if sig:
            sells.append({'ticker': p['ticker'], 'label': SELL_LABEL.get(sig[0], sig[0]), 'why': sig[1]})
        elif plan['status'] == 'DECIDE':
            watch.append({'ticker': p['ticker'], 'text': 'Hold date is today — it looks strong, so the date would move.'})
        elif plan['status'] == 'TARGET':
            watch.append({'ticker': p['ticker'], 'text': 'Above its target — sells on the first down day.'})
        elif plan['status'] == 'SELL':                     # stop/date hit inside T+2
            watch.append({'ticker': p['ticker'], 'text': 'Plan says sell, but it is not sellable yet (T+2).'})
    buys, skips, left, note = [], [], [], None
    picks = [p for p in ((result or {}).get('picks') or []) if p.get('verdict') == 'BUY'] \
        if (light == 'GREEN' and (result or {}).get('verdict') == 'BUY') else []
    if done_today:
        note = 'Today\'s decision is made. See the diary below.'
    elif light and light != 'GREEN':
        note = f"Light is {light} — it would not buy."
    elif not picks:
        note = 'Nothing on the buy list right now — it would keep its cash.'
    else:
        # Same walk as the real round; "has it traded today" only matters live.
        view = bars if live else {**bars, **{p['ticker']: {'price': float(p['price']), 'today': True, 'volume': 1.0}
                                             for p in picks}}
        going = {s['ticker'] for s in sells}
        after_sells = [p for p in opens if p['ticker'] not in going]
        freed = sum(p['qty'] * _mult(p, plans.get(p['ticker']))
                    * (bars[p['ticker']]['price'] if p['ticker'] in bars else float(p['buy_price']))
                    * (1 - FEE) for p in opens if p['ticker'] in going)
        buys, skips, left = _choose_buys(picks, after_sells, set(st.get('sold') or []) | going,
                                         cash + freed, equity, view)
        if not buys:
            note = ('All slots are full — it would not buy.' if len(after_sells) >= SLOTS
                    else 'Nothing on the list fits the rules right now.')
    return {
        'when': when, 'live': live, 'done_today': done_today, 'light': light, 'note': note,
        'buys': [{'ticker': b['ticker'], 'qty': b['qty'], 'price': b['price'], 'cost': round(b['cost'], 2),
                  'pos': b['pos'], 'setup': b['setup']} for b in buys],
        'skips': skips, 'left': left, 'sells': sells, 'watch': watch,
    }


def status(engine, result: dict | None = None, now: datetime | None = None) -> dict:
    """Everything the /robot page shows."""
    now = now or datetime.now(BD_TZ)
    acct = account(engine, now)
    as_of, day_final = exit_planner._latest(engine)
    opens = _positions(engine)
    closed = _positions(engine, 'CLOSED')
    pick_names = [p['ticker'] for p in ((result or {}).get('picks') or [])]
    bars = _bars(engine, [p['ticker'] for p in opens] + pick_names, as_of) if as_of else {}
    plans = _plans(engine, opens)

    positions, holdings = [], 0.0
    for p in opens:
        tk = p['ticker']
        plan, b = plans.get(tk) or {}, bars.get(tk)
        mult = _mult(p, plan)
        price = b['price'] if b else float(p['buy_price'])
        value = p['qty'] * mult * price
        holdings += value
        pnl = value - float(p['buy_cost'])
        held = int(plan.get('sessions_held') or 0)
        positions.append({
            'id': int(p['id']), 'ticker': tk, 'sector': p.get('sector'), 'setup': p.get('setup') or 'OTHER',
            'tag': p.get('tag') or 'RADAR', 'qty': int(round(p['qty'] * mult)),
            'buy_price': _clean(p['buy_price']), 'buy_date': p['buy_date'], 'buy_time': p.get('buy_time'),
            'buy_cost': _clean(p['buy_cost']), 'price': _clean(price),
            'day_pct': b.get('day_pct') if b else None, 'value': _clean(value),
            'pnl': _clean(pnl), 'pnl_pct': _clean(pnl / float(p['buy_cost']) * 100.0),
            'stop': plan.get('stop_price'), 'target': plan.get('target_price'),
            'hold_until': plan.get('hold_until'), 'sessions_held': held,
            'sessions_left': plan.get('sessions_left'), 'extended': plan.get('extended') or 0,
            'plan_status': plan.get('status') or 'HOLD', 'plan_label': plan.get('label') or 'HOLD',
            'plan_reason': plan.get('reason') or '', 'sellable': held >= 2,
            'adjusted': bool(plan.get('price_adjusted')),
            'list_pos': p.get('list_pos'), 'list_size': p.get('list_size'),
            'score': _clean(p.get('score'), 1), 'win_pct': _clean(p.get('win_pct'), 0),
            'why': p.get('why') or [], 'caution': p.get('caution'),
        })

    equity = acct['cash'] + holdings
    realized = sum(float(t['pnl'] or 0) for t in closed)
    wins = [t for t in closed if float(t['pnl'] or 0) > 0]
    losses = [t for t in closed if float(t['pnl'] or 0) <= 0]
    fees = (sum(float(t['buy_fee'] or 0) + float(t['sell_fee'] or 0) for t in closed)
            + sum(float(p['buy_fee'] or 0) for p in opens))

    def avg(xs):
        return round(sum(xs) / len(xs), 1) if xs else None

    def brief(t):
        return {'ticker': t['ticker'], 'pnl_pct': _clean(t['pnl_pct'], 1), 'pnl': _clean(t['pnl'], 0)} if t else None

    best = max(closed, key=lambda t: float(t['pnl_pct'] or 0)) if closed else None
    worst = min(closed, key=lambda t: float(t['pnl_pct'] or 0)) if closed else None
    trades = [{
        'id': int(t['id']), 'ticker': t['ticker'], 'setup': t.get('setup') or 'OTHER', 'qty': int(t['qty']),
        'buy_price': _clean(t['buy_price']), 'buy_date': t['buy_date'],
        'sell_price': _clean(t['sell_price']), 'sell_date': str(t['sell_date'])[:10],
        'buy_cost': _clean(t['buy_cost']), 'proceeds': _clean(t['proceeds']),
        'pnl': _clean(t['pnl']), 'pnl_pct': _clean(t['pnl_pct']),
        'sessions_held': t.get('sessions_held'), 'sell_code': t.get('sell_code'),
        'sell_label': SELL_LABEL.get(t.get('sell_code'), 'Sold'), 'sell_reason': t.get('sell_reason') or '',
        'list_pos': t.get('list_pos'), 'score': _clean(t.get('score'), 1), 'why': t.get('why') or [],
    } for t in closed]

    days = pd.read_sql_query(text(
        "SELECT date, light, cash, holdings, equity, n_positions, market, is_final FROM robot_days "
        "WHERE equity IS NOT NULL ORDER BY date"), engine)
    curve = [{'date': str(r.date)[:10], 'light': r.light, 'equity': _clean(r.equity), 'cash': _clean(r.cash),
              'holdings': _clean(r.holdings), 'n': int(r.n_positions or 0), 'market': _clean(r.market, 3),
              'final': bool(r.is_final)} for r in days.itertuples(index=False)]
    market_pct = None
    if curve and curve[0]['market'] and curve[-1]['market']:
        market_pct = round((curve[-1]['market'] / curve[0]['market'] - 1.0) * 100.0, 2)

    log = pd.read_sql_query(text(
        "SELECT id, date, time, kind, ticker, text, detail FROM robot_log ORDER BY id DESC LIMIT 400"), engine)
    diary = []
    for r in log.itertuples(index=False):
        try:
            det = json.loads(r.detail) if isinstance(r.detail, str) and r.detail else {}
        except ValueError:
            det = {}
        diary.append({'id': int(r.id), 'date': str(r.date)[:10],
                      'time': r.time if isinstance(r.time, str) else None, 'kind': r.kind,
                      'ticker': r.ticker if isinstance(r.ticker, str) else None, 'text': r.text,
                      'pnl': _clean(det.get('pnl'))})

    st = _load_day(engine, as_of) if as_of else {}
    tr = (result or {}).get('track_record') or {}
    p10 = tr.get('portfolio10') or {}
    return {
        'as_of': as_of, 'is_final': bool(day_final), 'updated_at': _stamp(now),
        'live': bool(as_of == now.strftime('%Y-%m-%d') and not day_final),
        'light': ((result or {}).get('light') or {}).get('state'),
        'account': {
            'start_cash': acct['start_cash'], 'started_on': acct['started_on'],
            'cash': _clean(acct['cash']), 'holdings': _clean(holdings), 'equity': _clean(equity),
            'pnl': _clean(equity - acct['start_cash']),
            'pnl_pct': _clean((equity / acct['start_cash'] - 1.0) * 100.0),
            'realized': _clean(realized), 'unrealized': _clean(equity - acct['start_cash'] - realized),
            'fees': _clean(fees), 'market_pct': market_pct, 'days': len(curve),
            'slots_used': len(opens),
        },
        'stats': {
            'closed': len(closed), 'wins': len(wins), 'losses': len(losses),
            'win_rate': round(len(wins) / len(closed) * 100.0, 0) if closed else None,
            'avg_win_pct': avg([float(t['pnl_pct'] or 0) for t in wins]),
            'avg_loss_pct': avg([float(t['pnl_pct'] or 0) for t in losses]),
            'avg_sessions': avg([float(t['sessions_held'] or 0) for t in closed]),
            'best': brief(best), 'worst': brief(worst),
        },
        'positions': positions, 'trades': trades, 'curve': curve, 'diary': diary,
        'next': _next_move(result, opens, plans, bars, acct['cash'], equity, st, as_of, bool(day_final), now),
        'rules': {
            'slots': SLOTS, 'max_new_per_day': MAX_NEW_PER_DAY, 'max_per_sector': MAX_PER_SECTOR,
            'fee_pct': FEE * 100.0, 'round_trip_pct': FEE * 200.0,
            'hold_sessions': exit_planner.HOLD_TREND, 'hold_max': exit_planner.HOLD_MAX,
            'stop_pct': exit_planner.STOP_TREND, 'red_run': exit_planner.RED_RUN,
            'stretch_pct': exit_planner.STRETCH,
            'closing_call': market_clock.call_text(now), 'window': market_clock.window_text(now),
        },
        'expect': {
            'win': (tr.get('buys') or {}).get('win'), 'avg': (tr.get('buys') or {}).get('avg'),
            'avg_win': (tr.get('buys') or {}).get('avg_win'), 'avg_loss': (tr.get('buys') or {}).get('avg_loss'),
            'cagr': p10.get('cagr'), 'max_dd': p10.get('max_dd'), 'period': tr.get('period'),
        },
    }
