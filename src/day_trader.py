"""Day-trade desk — scrip netting (same-day buy and sell), real prices, pretend money.

DSE plans to allow buying and selling the same share on the same day from
17 Dec 2026, at first for 28 of the DS30 stocks (ELIGIBLE). This module:

  WATCHES  those 28 stocks like a person at a screen: one light request to
           DSE's live feed every 30 seconds during the session (direct, ~20 KB,
           no pandas, no model). It keeps 1-minute bars (day_bars) so real
           intraday tests become possible, and 5-minute bars in memory for the
           EMA 9 / EMA 21 / RSI the video talks about.
  TRADES   two paper robots, 20,000 Tk of pretend money each, acting on every
           tick — not on a once-a-day cron:
             DIP    "Dip buyer"   buys a stock that falls 4% below yesterday's
                                  close, sells in the last minutes of trading.
             TREND  "Trend rider" the video's rule: EMA 9 crosses above EMA 21,
                                  price above the day's average price, RSI
                                  50-75, a burst of volume. Target +3%, stop
                                  -1.5%, sold when the trend breaks, flat by
                                  the close.
  REPORTS  everything the /netting page shows (status()).

What history says (netting_study.py, 28 stocks, 2018 -> Dec 2026, 1% costs):
every simple same-day rule LOST money. These stocks move about 2% in a day and
a round trip costs 1%. Dip 4% -> close: -0.35% a trade. Buying strength ->
close: -1.5% a trade. So both robots are an experiment the owner can watch
without risking money, and the page says so. Nothing here places an order.

State: SQLite (day_*). Every write is guarded, so a restart or a repeated tick
can never trade twice. Paper fills are the last traded price the robot sees.
"""
from __future__ import annotations

import json
import logging
import math
import threading
from datetime import datetime

import pytz
import requests
from sqlalchemy import bindparam, text

from src import market_clock

logger = logging.getLogger(__name__)

BD_TZ = pytz.timezone('Asia/Dhaka')
SNAPSHOT_URL = "https://www.dse.com.bd/api/live/snapshot"

# ---- scrip netting ----------------------------------------------------------- #
NETTING_START = '2026-12-17'    # DSE's planned first day (BSEC's final clearance was still pending on 10 Dec)
# 28 of the 30 DS30 companies. POWERGRID and LANKABAFIN are left out (Z category).
# DSE can change this list; a stock the feed marks 'Z' is dropped automatically.
ELIGIBLE = {
    'ACMELAB': 'Pharma', 'BEACONPHAR': 'Pharma', 'BXPHARMA': 'Pharma', 'RENATA': 'Pharma', 'SQURPHARMA': 'Pharma',
    'BRACBANK': 'Bank', 'CITYBANK': 'Bank', 'EBL': 'Bank', 'PRIMEBANK': 'Bank', 'PUBALIBANK': 'Bank',
    'BATBC': 'Food', 'FINEFOODS': 'Food', 'LOVELLO': 'Food', 'OLYMPIC': 'Food',
    'JAMUNAOIL': 'Fuel & Power', 'MJLBD': 'Fuel & Power', 'MPETROLEUM': 'Fuel & Power', 'PADMAOIL': 'Fuel & Power',
    'BSCPLC': 'Telecom', 'GP': 'Telecom', 'ROBI': 'Telecom',
    'BSRMLTD': 'Engineering', 'BSRMSTEEL': 'Engineering', 'WALTONHIL': 'Engineering',
    'IDLC': 'Finance', 'DELTALIFE': 'Insurance', 'LHB': 'Cement', 'BSC': 'Shipping',
}

# ---- the robots' rules ------------------------------------------------------- #
START_CASH = 20_000.0
SLOTS = 4                  # each buy is a quarter of what the robot is worth
FEE = 0.005                # per side: 0.4% commission + 0.1% slippage = 1% a round trip
MIN_FILL = 0.5             # skip a buy that cannot fill at least half a slot
POLL_SECS = 30             # how often the watcher looks at prices
BAR = 5                    # minutes per indicator bar
EXIT_LEAD = 6              # sell everything this many minutes before the close
WARM_BARS = 30             # 5-minute bars needed before EMA 21 / RSI mean anything
KEEP_BARS = 150            # 5-minute bars kept in memory per stock

DIP_PCT = 4.0              # DIP buys this far below yesterday's close
DIP_FIRST = 5              # ...from this many minutes after the open
DIP_LAST = 30              # ...until this many minutes before the close

TREND_TARGET = 3.0         # TREND sells at +3%
TREND_STOP = 1.5           # ...or -1.5%
TREND_RSI = (50.0, 75.0)   # rising, not yet overbought
TREND_VOL_X = 1.5          # the signal bar trades 1.5x the last ten bars
TREND_ROOM = 2.0           # only stocks whose usual day range can cover the 1% cost
TREND_FIRST = 20           # no buys in the first 20 minutes
TREND_LAST = 45            # ...or the last 45
TREND_MAX_DAY = 3          # at most 3 new trend buys a day
SKIP_NOTES = 6             # "why it did not buy" notes per robot per day

BOOKS = {
    'DIP': {
        'name': 'Dip buyer', 'emoji': '🧲',
        'line': f"Buys a stock that falls {DIP_PCT:g}% in the day. Sells before the close.",
        'rules': [
            f"Buys when a stock trades {DIP_PCT:g}% or more below yesterday's close.",
            "Sells everything in the last minutes of trading. No target, no stop.",
            f"{SLOTS} equal slots. One trade per stock per day.",
        ],
        'tested': {'text': "8-year test: won 34% of trades, lost 0.35% a trade on average after costs.",
                   'win': 34, 'avg': -0.35, 'n': 2043},
    },
    'TREND': {
        'name': 'Trend rider', 'emoji': '📈',
        'line': "The video's rule: EMA 9 crosses above EMA 21, with RSI and volume.",
        'rules': [
            "Buys when the fast average (EMA 9) crosses above the slow one (EMA 21) on 5-minute bars.",
            f"Only if the price is above today's average price, RSI is {TREND_RSI[0]:g}–{TREND_RSI[1]:g}, "
            f"and the bar trades {TREND_VOL_X:g}× the usual.",
            f"Sells at +{TREND_TARGET:g}%, at −{TREND_STOP:g}%, when the trend breaks, or before the close.",
            f"{SLOTS} equal slots. At most {TREND_MAX_DAY} buys a day.",
        ],
        'tested': {'text': "8-year test of buying strength and selling at the close: won 20%, lost 1.5% a trade. "
                           "Even selling at the day's exact top made only +0.5%.",
                   'win': 20, 'avg': -1.48, 'n': 12203},
    },
}
SELL_LABEL = {'CLOSE': 'End of day', 'TARGET': 'Target hit', 'STOP': 'Stop hit', 'TREND': 'Trend broke',
              'SETTLED': 'Sold after settlement'}

# What the price history says (netting_study.py, run 12 Dec 2026). Shown on the page.
STUDY = {
    'period': '2018 – Dec 2026', 'stocks': 28, 'round_trip_pct': FEE * 200.0,
    'range_median': 1.96, 'days_over_3': 28,
    'perfect_avg': 1.38,                     # buy the exact low, sell the exact high, after costs
    'open_close': {'win': 19, 'avg': -1.23},
    'dip': {'pct': 4, 'win': 34, 'avg': -0.35, 'n': 2043},
    'up': {'pct': 2, 'win': 20, 'avg': -1.48, 'n': 12203, 'top_avg': 0.52},
}

_LOCK = threading.RLock()
_READY = False
_HTTP = requests.Session()


# ------------------------------------------------------------------------- #
# Small helpers
# ------------------------------------------------------------------------- #
def _stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(BD_TZ)).isoformat(timespec='seconds')


def _tk(n: float) -> str:
    return f"{n:,.0f} Tk"


def _r(x, nd=2):
    if x is None:
        return None
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if (math.isnan(x) or math.isinf(x)) else round(x, nd)


def _circuit(prev_close: float) -> float:
    """DSE daily price limit for a stock, by its previous close (approximate bands)."""
    for top, lim in ((200, .10), (500, .0875), (1000, .075), (2000, .0625), (5000, .05)):
        if prev_close <= top:
            return lim
    return .0375


def _span(minutes: int) -> str:
    h, m = divmod(max(int(minutes), 0), 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def _ema2(vals: list, n: int):
    """(EMA one bar ago, EMA now) or (None, None)."""
    if len(vals) < n + 1:
        return None, None
    k = 2.0 / (n + 1)
    e = sum(vals[:n]) / n
    prev = e
    for v in vals[n:]:
        prev = e
        e = v * k + e * (1 - k)
    return prev, e


def _rsi(vals: list, n: int = 14):
    if len(vals) < n + 1:
        return None
    gain = loss = 0.0
    for i in range(1, n + 1):
        d = vals[i] - vals[i - 1]
        gain += max(d, 0.0)
        loss += max(-d, 0.0)
    gain, loss = gain / n, loss / n
    for i in range(n + 1, len(vals)):
        d = vals[i] - vals[i - 1]
        gain = (gain * (n - 1) + max(d, 0.0)) / n
        loss = (loss * (n - 1) + max(-d, 0.0)) / n
    if loss == 0:
        return 100.0 if gain > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + gain / loss)


# ------------------------------------------------------------------------- #
# Storage
# ------------------------------------------------------------------------- #
def ensure_tables(engine) -> None:
    global _READY
    if _READY:
        return
    with engine.begin() as cx:
        # 1-minute price bars of the eligible stocks: the intraday history DSE does not publish.
        cx.execute(text("""CREATE TABLE IF NOT EXISTS day_bars (
            ticker TEXT NOT NULL, date TEXT NOT NULL, minute INTEGER NOT NULL,
            o REAL, h REAL, l REAL, c REAL, vol REAL, val REAL,
            PRIMARY KEY (ticker, date, minute)) WITHOUT ROWID"""))
        cx.execute(text("CREATE INDEX IF NOT EXISTS ix_day_bars_date ON day_bars (date)"))
        cx.execute(text("""CREATE TABLE IF NOT EXISTS day_account (
            book TEXT PRIMARY KEY, start_cash REAL NOT NULL, cash REAL NOT NULL,
            started_on TEXT NOT NULL, created_at TEXT, updated_at TEXT)"""))
        # One row per round trip: OPEN while held, CLOSED once sold.
        cx.execute(text("""CREATE TABLE IF NOT EXISTS day_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT, book TEXT NOT NULL, ticker TEXT NOT NULL, sector TEXT,
            qty INTEGER NOT NULL, buy_price REAL NOT NULL, buy_date TEXT NOT NULL, buy_time TEXT, buy_min INTEGER,
            buy_fee REAL NOT NULL, buy_cost REAL NOT NULL, day_pct REAL, why TEXT, target REAL, stop REAL,
            practice INTEGER DEFAULT 0, status TEXT NOT NULL DEFAULT 'OPEN',
            sell_price REAL, sell_date TEXT, sell_time TEXT, sell_fee REAL, proceeds REAL,
            sell_code TEXT, sell_reason TEXT, pnl REAL, pnl_pct REAL, minutes_held INTEGER)"""))
        cx.execute(text("CREATE INDEX IF NOT EXISTS ix_day_trades_book ON day_trades (book, status)"))
        cx.execute(text("""CREATE TABLE IF NOT EXISTS day_days (
            book TEXT NOT NULL, date TEXT NOT NULL, cash REAL, holdings REAL, equity REAL, trades INTEGER,
            pnl REAL, ds30_pct REAL, is_final INTEGER DEFAULT 0, state TEXT, updated_at TEXT,
            PRIMARY KEY (book, date))"""))
        cx.execute(text("""CREATE TABLE IF NOT EXISTS day_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, book TEXT, date TEXT NOT NULL, time TEXT, kind TEXT NOT NULL,
            ticker TEXT, text TEXT NOT NULL, detail TEXT)"""))
    _READY = True


def _log(cx, book: str | None, day: str, clock: str, kind: str, ticker: str | None, msg: str,
         detail: dict | None = None) -> None:
    cx.execute(text("INSERT INTO day_log (book, date, time, kind, ticker, text, detail) "
                    "VALUES (:b, :d, :t, :k, :tk, :x, :j)"),
               {'b': book, 'd': day, 't': clock, 'k': kind, 'tk': ticker, 'x': msg,
                'j': json.dumps(detail) if detail else None})


def reset(engine) -> None:
    """Wipe both robots and the recorded bars (tests / an explicit owner request only)."""
    ensure_tables(engine)
    with engine.begin() as cx:
        for tb in ('day_account', 'day_trades', 'day_days', 'day_log', 'day_bars'):
            cx.execute(text(f"DELETE FROM {tb}"))
    with _LOCK:
        _W.update(_fresh_watch())


def _accounts(engine, now: datetime) -> dict:
    """book -> account row. Created with START_CASH the first time."""
    ensure_tables(engine)
    with engine.connect() as cx:
        rows = cx.execute(text("SELECT book, start_cash, cash, started_on FROM day_account")).fetchall()
    have = {r[0]: {'start_cash': float(r[1]), 'cash': float(r[2]), 'started_on': str(r[3])[:10]} for r in rows}
    missing = [b for b in BOOKS if b not in have]
    if missing:
        day, clock = now.strftime('%Y-%m-%d'), now.strftime('%H:%M')
        with engine.begin() as cx:
            for b in missing:
                made = cx.execute(text(
                    "INSERT OR IGNORE INTO day_account (book, start_cash, cash, started_on, created_at, updated_at) "
                    "VALUES (:b, :s, :s, :d, :t, :t)"), {'b': b, 's': START_CASH, 'd': day, 't': _stamp(now)})
                if made.rowcount == 1:
                    practice = (" Same-day selling is planned to start on 17 Dec; until then this is practice."
                                if day < NETTING_START else '')
                    _log(cx, b, day, clock, 'START', None,
                         f"{BOOKS[b]['name']} switched on with {_tk(START_CASH)} of pretend money. "
                         f"{BOOKS[b]['line']} It watches the {len(ELIGIBLE)} scrip-netting stocks every "
                         f"{POLL_SECS} seconds while the market is open.{practice}")
                    logger.info(f"day trader: {b} account created with {START_CASH:,.0f} Tk")
                have[b] = {'start_cash': START_CASH, 'cash': START_CASH, 'started_on': day}
    return have


def _trades(engine, status: str, book: str | None = None, limit: int = 400) -> list:
    q = ("SELECT id, book, ticker, sector, qty, buy_price, buy_date, buy_time, buy_min, buy_fee, buy_cost, "
         "day_pct, why, target, stop, practice, status, sell_price, sell_date, sell_time, sell_fee, proceeds, "
         "sell_code, sell_reason, pnl, pnl_pct, minutes_held FROM day_trades WHERE status = :s "
         + ("AND book = :b " if book else "")
         + ("ORDER BY id" if status == 'OPEN' else "ORDER BY id DESC LIMIT :n"))
    with engine.connect() as cx:
        rows = cx.execute(text(q), {'s': status, 'b': book, 'n': limit}).mappings().all()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d['why'] = json.loads(d['why']) if d.get('why') else []
        except ValueError:
            d['why'] = []
        d['buy_date'] = str(d['buy_date'])[:10]
        out.append(d)
    return out


def _day_state(engine, book: str, day: str) -> dict:
    with engine.connect() as cx:
        row = cx.execute(text("SELECT state FROM day_days WHERE book = :b AND date = :d"),
                         {'b': book, 'd': day}).fetchone()
    try:
        st = json.loads(row[0]) if row and row[0] else {}
    except ValueError:
        st = {}
    st.setdefault('noted', [])
    st.setdefault('skips', 0)
    return st


def _put_day(engine, book: str, day: str, **cols) -> None:
    cols['updated_at'] = _stamp()
    if 'state' in cols and not isinstance(cols['state'], str):
        cols['state'] = json.dumps(cols['state'])
    sets = ', '.join(f"{k} = :{k}" for k in cols)
    with engine.begin() as cx:
        cx.execute(text("INSERT OR IGNORE INTO day_days (book, date) VALUES (:b, :d)"), {'b': book, 'd': day})
        cx.execute(text(f"UPDATE day_days SET {sets} WHERE book = :b AND date = :d"), {**cols, 'b': book, 'd': day})


# ------------------------------------------------------------------------- #
# The watcher's memory (small: 28 stocks)
# ------------------------------------------------------------------------- #
class _Stock:
    __slots__ = ('q', 'bar', 'saved', 'spark', 'c5', 'v5', 'cur', 'ind', 'fresh', 'usual_range', 'usual_value')

    def __init__(self):
        self.q = None            # latest quote
        self.bar = None          # today's forming 1-minute bar [minute, o, h, l, c]
        self.saved = None        # the bar tuple last written to the DB
        self.spark = []          # today's price line: [[minute, price], ...]
        self.c5 = []             # closes of finished 5-minute bars (carried across days)
        self.v5 = []             # value traded in each of those bars (mn Tk)
        self.cur = None          # forming 5-minute bar [date, slot, close, value_at_start, value_now]
        self.ind = {}            # EMA 9 / EMA 21 / RSI at the last finished bar
        self.fresh = False       # a 5-minute bar has just finished (TREND looks once per bar)
        self.usual_range = None  # median day range (%) of the last 20 sessions
        self.usual_value = None  # average value traded a day (mn Tk), last 20 sessions


def _fresh_watch() -> dict:
    return {'date': None, 'quotes_date': None, 'stocks': {t: _Stock() for t in ELIGIBLE}, 'warmed': False,
            'usual_for': None, 'index': {}, 'breadth': {}, 'tick_at': None, 'ok': None, 'fails': 0,
            'ticks': 0, 'version': 0, 'books': {}, 'books_for': None, 'wrapped': None, 'spark_date': None,
            'payload': None, 'payload_key': None}


_W: dict = _fresh_watch()


def _indicators(st: _Stock) -> dict:
    c = st.c5
    p9, e9 = _ema2(c, 9)
    p21, e21 = _ema2(c, 21)
    out = {'ema9': e9, 'ema21': e21, 'rsi': _rsi(c), 'bars': len(c), 'up': None, 'cross': None, 'vol_x': None}
    if e9 is not None and e21 is not None and len(c) >= WARM_BARS:
        out['up'] = bool(e9 > e21)
        if p9 is not None and p21 is not None:
            if e9 > e21 and p9 <= p21:
                out['cross'] = 'UP'
            elif e9 < e21 and p9 >= p21:
                out['cross'] = 'DOWN'
    if len(st.v5) >= 4:
        prev = st.v5[-11:-1]
        base = sum(prev) / len(prev) if prev else 0.0
        out['vol_x'] = (st.v5[-1] / base) if base > 0 else (None if st.v5[-1] <= 0 else 9.9)
    return out


def _close_bar(st: _Stock) -> None:
    """The forming 5-minute bar is finished: add it to the history, refresh the indicators."""
    if not st.cur:
        return
    st.c5.append(st.cur[2])
    st.v5.append(max(st.cur[4] - st.cur[3], 0.0))
    if len(st.c5) > KEEP_BARS:
        del st.c5[:-KEEP_BARS], st.v5[:-KEEP_BARS]
    st.cur = None
    st.ind = _indicators(st)
    st.fresh = True


def _slot(minute: int, open_min: int) -> int:
    return minute - ((minute - open_min) % BAR)


def _warm(engine, today: str) -> None:
    """Rebuild the 5-minute history (and the latest day's price line) from stored 1-minute bars."""
    with engine.connect() as cx:
        days = [str(r[0])[:10] for r in cx.execute(text(
            "SELECT DISTINCT date FROM day_bars ORDER BY date DESC LIMIT 4")).fetchall()]
        if not days:
            return
        rows = cx.execute(text(
            "SELECT ticker, date, minute, c, val FROM day_bars WHERE date >= :a ORDER BY ticker, date, minute"),
            {'a': min(days)}).fetchall()
    open_min, latest = market_clock.DEFAULT_OPEN, days[0]
    seen: dict = {}                                          # ticker -> (date, value so far) at the previous minute
    for tk, date, minute, c, val in rows:
        st = _W['stocks'].get(tk)
        if st is None or not c:
            continue
        date, minute, c, val = str(date)[:10], int(minute), float(c), float(val or 0)
        slot = _slot(minute, open_min)
        if st.cur and (st.cur[0] != date or st.cur[1] != slot):
            _close_bar(st)
        if not st.cur:
            prev = seen.get(tk)
            start = prev[1] if (prev and prev[0] == date) else val
            st.cur = [date, slot, c, min(start, val), val]
        st.cur[2], st.cur[4] = c, val
        seen[tk] = (date, val)
        if date == latest:
            st.spark.append([minute, c])
    for st in _W['stocks'].values():
        if st.cur and st.cur[0] != today:
            _close_bar(st)
        st.fresh = False
    _W['spark_date'] = latest


def _load_usual(engine, today: str) -> None:
    """Usual day range and value per stock, from the daily table (last 20 sessions before today)."""
    names = sorted(ELIGIBLE)
    with engine.connect() as cx:
        rows = cx.execute(text(
            "SELECT ticker, date, high, low, close, value_mn FROM stock_data WHERE ticker IN :t "
            "AND date < :d AND date >= date(:d, '-70 day') AND close > 0 ORDER BY ticker, date")
            .bindparams(bindparam('t', expanding=True)), {'t': names, 'd': today}).fetchall()
    by: dict = {}
    for tk, _d, h, lo, c, val in rows:
        by.setdefault(tk, []).append((float(h or 0), float(lo or 0), float(c), float(val or 0)))
    for tk, st in _W['stocks'].items():
        xs = by.get(tk) or []
        rng, vals = [], []
        for i in range(max(1, len(xs) - 20), len(xs)):
            h, lo, _c, val = xs[i]
            pc = xs[i - 1][2]
            if pc > 0 and h >= lo > 0:
                rng.append((h - lo) / pc * 100.0)
            if val > 0:
                vals.append(val)
        rng.sort()
        st.usual_range = rng[len(rng) // 2] if rng else None
        st.usual_value = (sum(vals) / len(vals)) if vals else None
    _W['usual_for'] = today


# ------------------------------------------------------------------------- #
# The feed
# ------------------------------------------------------------------------- #
def fetch_snapshot(timeout: float = 12.0) -> dict | None:
    """One GET of DSE's live snapshot. Direct first (CloudFront: ~30 ms from the
    server, ~20 KB); the scraper's proxy only if that fails."""
    headers = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}
    try:
        r = _HTTP.get(SNAPSHOT_URL, headers=headers, timeout=timeout)
        if r.status_code == 200:
            return r.json()
        logger.warning(f"day trader: feed answered {r.status_code}; trying the proxy")
    except Exception as e:
        logger.warning(f"day trader: direct feed failed ({type(e).__name__}); trying the proxy")
    try:
        from src.dse_scraper import PROXIES
        from src.dse_tls import dse_get
        r = dse_get(SNAPSHOT_URL, proxies=PROXIES, headers=headers, timeout=max(timeout, 25))
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        logger.error(f"day trader: feed failed through the proxy too: {e}")
    return None


def _parse(snap: dict) -> tuple:
    """(session date of the prices, {ticker: quote}, {index}, {breadth})."""
    market = snap.get('market') or {}
    sess = market.get('session') or {}
    date = str(sess.get('sessionDate') or '')[:10]
    if not date:
        try:
            date = datetime.strptime(market['totals']['tradeTime'].split(' at ')[0].strip(),
                                     "%b %d, %Y").strftime('%Y-%m-%d')
        except Exception:
            date = None
    prices = snap.get('prices') or {}
    ix = {c: i for i, c in enumerate(prices.get('cols') or [])}
    quotes = {}
    need = ('code', 'ltp', 'ycp', 'open', 'high', 'low', 'volume', 'value', 'trades', 'board')
    if all(k in ix for k in need):
        for row in prices.get('rows') or []:
            tk = row[ix['code']]
            if tk not in ELIGIBLE or row[ix['board']] != 'PUBLIC':
                continue

            def f(k):
                try:
                    return float(row[ix[k]] or 0)
                except (TypeError, ValueError):
                    return 0.0
            quotes[tk] = {'ltp': f('ltp'), 'ycp': f('ycp'), 'open': f('open'), 'high': f('high'), 'low': f('low'),
                          'vol': f('volume'), 'val': f('value'), 'trades': int(f('trades')),
                          'cat': str(row[ix['category']]) if 'category' in ix else 'A'}
    index = {}
    for it in market.get('indices') or []:
        if isinstance(it, dict) and it.get('key'):
            index[str(it['key'])] = {'value': _r(it.get('value')), 'pct': _r(it.get('percent'))}
    return date, quotes, index, (market.get('breadth') or {})


def _tradable(q: dict | None) -> bool:
    return bool(q and q['ltp'] > 0 and q['vol'] > 0 and q['ycp'] > 0)


def _pct(q: dict) -> float:
    return (q['ltp'] / q['ycp'] - 1.0) * 100.0


def _locked_down(q: dict) -> bool:
    """Sitting on its lower price limit: sellers queue, nobody buys — a sell would not fill."""
    floor = q['ycp'] * (1.0 - _circuit(q['ycp']))
    return q['ltp'] <= floor + 0.11 and q['ltp'] <= q['low'] + 1e-9


def _locked_up(q: dict) -> bool:
    cap = q['ycp'] * (1.0 + _circuit(q['ycp']))
    return q['ltp'] >= cap - 0.11 and q['ltp'] >= q['high'] - 1e-9


def _ingest(engine, quotes: dict, now: datetime, today: str) -> None:
    """Fold one tick into the bars. Writes only what changed."""
    minute = now.hour * 60 + now.minute
    s = market_clock.session(now)
    minute = min(minute, s['post'])                         # late ticks belong to the closing bar
    slot = _slot(minute, s['open'])
    rows = []
    if _W['spark_date'] != today:                           # first live tick of a new session
        for st in _W['stocks'].values():
            st.spark = []
        _W['spark_date'] = today
    for tk, q in quotes.items():
        st = _W['stocks'][tk]
        old = st.q
        st.q = q
        if not _tradable(q):
            continue
        px = q['ltp']
        if st.bar is None or st.bar[0] != minute:
            st.bar = [minute, px, px, px, px]
        else:
            st.bar[2], st.bar[3], st.bar[4] = max(st.bar[2], px), min(st.bar[3], px), px
        if old and _W['quotes_date'] == today:              # a new day high/low printed between two looks
            if q['high'] > old['high'] > 0:
                st.bar[2] = max(st.bar[2], q['high'])
            if 0 < q['low'] < old['low']:
                st.bar[3] = min(st.bar[3], q['low'])
        if st.spark and st.spark[-1][0] == minute:
            st.spark[-1][1] = px
        else:
            st.spark.append([minute, px])
        if st.cur and (st.cur[0] != today or st.cur[1] != slot):
            _close_bar(st)
        if not st.cur:
            # First look today (or after a restart): start from now, never count the whole day as one bar.
            start = old['val'] if (old and _W['quotes_date'] == today) else q['val']
            st.cur = [today, slot, px, min(start, q['val']), q['val']]
        st.cur[2], st.cur[4] = px, q['val']
        rec = (tk, today, minute, st.bar[1], st.bar[2], st.bar[3], st.bar[4], q['vol'], q['val'])
        if rec != st.saved:
            st.saved = rec
            rows.append({'t': tk, 'd': today, 'm': minute, 'o': rec[3], 'h': rec[4], 'l': rec[5], 'c': rec[6],
                         'v': rec[7], 'x': rec[8]})
    if rows:
        with engine.begin() as cx:
            cx.execute(text(
                "INSERT INTO day_bars (ticker, date, minute, o, h, l, c, vol, val) "
                "VALUES (:t, :d, :m, :o, :h, :l, :c, :v, :x) ON CONFLICT (ticker, date, minute) DO UPDATE SET "
                "h = excluded.h, l = excluded.l, c = excluded.c, vol = excluded.vol, val = excluded.val"), rows)


# ------------------------------------------------------------------------- #
# Paper orders
# ------------------------------------------------------------------------- #
def _books(engine, now: datetime, reload: bool = False) -> dict:
    """book -> {'cash', 'start_cash', 'opens', 'today': tickers bought today, 'st': day state}."""
    today = now.strftime('%Y-%m-%d')
    if not reload and _W['books_for'] == today and _W['books']:
        return _W['books']
    acct = _accounts(engine, now)
    opens = _trades(engine, 'OPEN')
    with engine.connect() as cx:
        bought = cx.execute(text("SELECT book, ticker FROM day_trades WHERE buy_date = :d"), {'d': today}).fetchall()
    books = {}
    for b in BOOKS:
        books[b] = {'cash': acct[b]['cash'], 'start_cash': acct[b]['start_cash'],
                    'started_on': acct[b]['started_on'],
                    'opens': [p for p in opens if p['book'] == b],
                    'today': {r[1] for r in bought if r[0] == b},
                    'st': _day_state(engine, b, today)}
    _W['books'], _W['books_for'] = books, today
    return books


def _equity(bk: dict) -> float:
    total = bk['cash']
    for p in bk['opens']:
        q = _W['stocks'][p['ticker']].q if p['ticker'] in _W['stocks'] else None
        total += p['qty'] * (q['ltp'] if _tradable(q) else float(p['buy_price']))
    return total


def _note(engine, book: str, bk: dict, day: str, clock: str, key: str, kind: str, ticker, msg: str) -> bool:
    if key in bk['st']['noted']:
        return False
    bk['st']['noted'].append(key)
    with engine.begin() as cx:
        _log(cx, book, day, clock, kind, ticker, msg)
    _put_day(engine, book, day, state=bk['st'])
    _W['version'] += 1
    return True


def _buy(engine, book: str, bk: dict, tk: str, q: dict, now: datetime, why: list, target, stop, plan: str) -> bool:
    day, clock, minute = now.strftime('%Y-%m-%d'), now.strftime('%H:%M'), now.hour * 60 + now.minute
    slot = _equity(bk) / SLOTS
    px = q['ltp']
    per_share = px * (1 + FEE)
    qty = int(min(slot, bk['cash']) // per_share)
    if qty < 1 or qty * px < MIN_FILL * slot:
        _note(engine, book, bk, day, clock, f"nocash:{tk}", 'SKIP', tk,
              f"Skipped {tk}: " + (f"one share ({px:g} Tk) costs more than one slot."
                                   if per_share > slot else "not enough cash left."))
        return False
    cost = qty * per_share
    pct = _pct(q)
    msg = (f"Bought {qty} {tk} at {px:g} ({pct:+.1f}% today) = {_tk(cost)} with costs. "
           f"{' '.join(why)} Plan: {plan}")
    with engine.begin() as cx:
        made = cx.execute(text(
            "INSERT INTO day_trades (book, ticker, sector, qty, buy_price, buy_date, buy_time, buy_min, buy_fee, "
            "buy_cost, day_pct, why, target, stop, practice, status) "
            "SELECT :b, :tk, :sec, :qty, :px, :d, :t, :m, :fee, :cost, :pct, :why, :tg, :sp, :pr, 'OPEN' "
            "WHERE NOT EXISTS (SELECT 1 FROM day_trades WHERE book = :b AND ticker = :tk "
            "AND (status = 'OPEN' OR buy_date = :d))"),
            {'b': book, 'tk': tk, 'sec': ELIGIBLE.get(tk), 'qty': qty, 'px': px, 'd': day, 't': clock, 'm': minute,
             'fee': qty * px * FEE, 'cost': cost, 'pct': pct, 'why': json.dumps(why), 'tg': target, 'sp': stop,
             'pr': 1 if day < NETTING_START else 0})
        if made.rowcount != 1:
            return False
        paid = cx.execute(text("UPDATE day_account SET cash = cash - :c, updated_at = :t "
                               "WHERE book = :b AND cash >= :c"), {'c': cost, 't': _stamp(now), 'b': book})
        if paid.rowcount != 1:
            raise RuntimeError(f"day trader: not enough cash for {tk}")      # rolls the insert back
        _log(cx, book, day, clock, 'BUY', tk, msg, {'price': px, 'qty': qty, 'cost': round(cost, 2)})
    logger.info(f"day trader [{book}]: {msg}")
    return True


def _sell(engine, book: str, p: dict, q: dict, now: datetime, code: str, reason: str) -> bool:
    day, clock, minute = now.strftime('%Y-%m-%d'), now.strftime('%H:%M'), now.hour * 60 + now.minute
    px = q['ltp']
    gross = p['qty'] * px
    fee = gross * FEE
    proceeds = gross - fee
    pnl = proceeds - float(p['buy_cost'])
    pnl_pct = pnl / float(p['buy_cost']) * 100.0
    held = (minute - int(p['buy_min'] or minute)) if p['buy_date'] == day else None
    msg = (f"Sold {p['qty']} {p['ticker']} at {px:g} — {SELL_LABEL.get(code, 'sold').lower()}. "
           f"{'Profit' if pnl >= 0 else 'Loss'} {_tk(abs(pnl))} ({pnl_pct:+.1f}%) after costs"
           + (f", held {_span(held)}." if held is not None else '.') + (f" {reason}" if reason else ''))
    with engine.begin() as cx:
        done = cx.execute(text(
            "UPDATE day_trades SET status = 'CLOSED', sell_price = :px, sell_date = :d, sell_time = :t, "
            "sell_fee = :fee, proceeds = :pr, sell_code = :code, sell_reason = :why, pnl = :pnl, pnl_pct = :pct, "
            "minutes_held = :n WHERE id = :id AND status = 'OPEN'"),
            {'px': px, 'd': day, 't': clock, 'fee': fee, 'pr': proceeds, 'code': code, 'why': reason,
             'pnl': pnl, 'pct': pnl_pct, 'n': held, 'id': p['id']})
        if done.rowcount != 1:
            return False
        cx.execute(text("UPDATE day_account SET cash = cash + :x, updated_at = :t WHERE book = :b"),
                   {'x': proceeds, 't': _stamp(now), 'b': book})
        _log(cx, book, day, clock, 'SELL', p['ticker'], msg,
             {'code': code, 'price': px, 'qty': p['qty'], 'pnl': round(pnl, 2), 'pnl_pct': round(pnl_pct, 2)})
    logger.info(f"day trader [{book}]: {msg}")
    return True


# ------------------------------------------------------------------------- #
# The two robots
# ------------------------------------------------------------------------- #
def _dip_level(ycp: float) -> float:
    return math.floor(ycp * (1.0 - DIP_PCT / 100.0) * 10.0 + 1e-9) / 10.0


def _exit_signal(book: str, p: dict, q: dict, st: _Stock, minute: int, s: dict, today: str, sessions: int):
    """(code, reason) when this holding should be sold now, else None."""
    if p['buy_date'] != today:                              # could not be sold on its own day
        return ('SETTLED', "It could not be sold on the day it was bought, so it was sold once the "
                           "shares settled.") if sessions >= 2 else None
    if minute >= s['close'] - EXIT_LEAD:
        return 'CLOSE', "The robot never keeps a day trade overnight."
    if book == 'TREND':
        buy = float(p['buy_price'])
        if q['ltp'] <= buy * (1 - TREND_STOP / 100.0):
            return 'STOP', f"It fell {TREND_STOP:g}% below the buy price."
        if q['ltp'] >= buy * (1 + TREND_TARGET / 100.0):
            return 'TARGET', f"It rose {TREND_TARGET:g}% above the buy price."
        if st.fresh and st.ind.get('up') is False:
            return 'TREND', "The fast average fell back below the slow one."
    return None


def _trend_check(st: _Stock, q: dict) -> tuple:
    """(ok, why list, first failing reason) for a fresh up-cross."""
    ind, why = st.ind, []
    pct = _pct(q)
    vwap = (q['val'] * 1e6 / q['vol']) if q['vol'] > 0 and q['val'] > 0 else None
    rsi, volx = ind.get('rsi'), ind.get('vol_x')
    if st.usual_range is None or st.usual_range < TREND_ROOM:
        return False, why, None                             # a calm stock cannot cover the 1% cost: never traded, not news
    if pct <= 0:
        return False, why, f"it is not up on the day ({pct:+.1f}%)"
    if _locked_up(q) or pct >= _circuit(q['ycp']) * 100.0 - 2.0:
        return False, why, "it is too close to its upper price limit"
    if vwap is None or q['ltp'] <= vwap:
        return False, why, "the price is below today's average price"
    if rsi is None or not (TREND_RSI[0] <= rsi <= TREND_RSI[1]):
        return False, why, (f"RSI is {rsi:.0f} (wants {TREND_RSI[0]:g}–{TREND_RSI[1]:g})" if rsi is not None
                            else "RSI is not ready")
    if volx is None or volx < TREND_VOL_X:
        return False, why, (f"volume was weak ({volx:.1f}× the usual; wants {TREND_VOL_X:g}×)" if volx is not None
                            else "no volume in the signal bar")
    why = ["Up-trend started: EMA 9 crossed above EMA 21.",
           f"Price {q['ltp']:g} is above today's average price {vwap:.1f}.",
           f"RSI {rsi:.0f}, volume {volx:.1f}× the usual."]
    return True, why, None


def _act(engine, now: datetime) -> None:
    """Let both robots look at the latest prices and act."""
    today, clock, minute = now.strftime('%Y-%m-%d'), now.strftime('%H:%M'), now.hour * 60 + now.minute
    ph = market_clock.phase(now)
    if ph not in ('open', 'post'):
        return
    s = market_clock.session(now)
    books = _books(engine, now)
    stocks = _W['stocks']
    traded = False
    sessions = None

    for book, bk in books.items():
        # ---- sells first --------------------------------------------------- #
        for p in list(bk['opens']):
            st = stocks.get(p['ticker'])
            q = st.q if st else None
            if p['buy_date'] != today and sessions is None:
                with engine.connect() as cx:
                    sessions = int(cx.execute(text(
                        "SELECT COUNT(DISTINCT date) FROM day_bars WHERE date > :d"),
                        {'d': p['buy_date']}).scalar() or 0)
            sig = _exit_signal(book, p, q, st, minute, s, today, sessions or 0) if _tradable(q) else None
            if not sig:
                continue
            if _locked_down(q):
                _note(engine, book, bk, today, clock, f"locked:{p['ticker']}", 'WAIT', p['ticker'],
                      f"{p['ticker']}: time to sell ({SELL_LABEL.get(sig[0], sig[0]).lower()}), but it is stuck "
                      f"at its lower price limit — no buyers. Will keep trying.")
                continue
            if _sell(engine, book, p, q, now, sig[0], sig[1]):
                traded = True
        if traded:
            bk = _books(engine, now, reload=True)[book]

        # ---- buys ------------------------------------------------------------ #
        if ph != 'open':
            continue
        free = SLOTS - len(bk['opens'])
        held = {p['ticker'] for p in bk['opens']}
        if book == 'DIP':
            if not (s['open'] + DIP_FIRST <= minute <= s['close'] - DIP_LAST) or free <= 0:
                continue
            cands = []
            for tk, st in stocks.items():
                q = st.q
                if tk in held or tk in bk['today'] or not _tradable(q) or q['cat'] == 'Z':
                    continue
                pct = _pct(q)
                # Past the daily limit = a corporate action moved the reference price, not a dip.
                if q['ltp'] <= _dip_level(q['ycp']) and pct > -(_circuit(q['ycp']) * 100.0 + 2.0):
                    cands.append((pct, tk))
            for pct, tk in sorted(cands)[:free]:              # the deepest fall first
                q = stocks[tk].q
                why = [f"It fell {abs(pct):.1f}% below yesterday's close ({q['ycp']:g}); the robot buys at "
                       f"{DIP_PCT:g}% or more."]
                if _buy(engine, book, bk, tk, q, now, why, None, None,
                        "sell in the last minutes of trading today."):
                    traded = True
                    bk = _books(engine, now, reload=True)[book]
        else:
            in_window = s['open'] + TREND_FIRST <= minute <= s['close'] - TREND_LAST
            cands = []
            for tk, st in stocks.items():
                if not st.fresh or st.ind.get('cross') != 'UP':
                    continue
                q = st.q
                if tk in held or tk in bk['today'] or not _tradable(q) or q['cat'] == 'Z' or not in_window:
                    continue
                ok, why, fail = _trend_check(st, q)
                if ok:
                    cands.append((-(st.ind.get('vol_x') or 0), tk, why))
                elif fail and bk['st']['skips'] < SKIP_NOTES:
                    if _note(engine, book, bk, today, clock, f"skip:{tk}", 'SKIP', tk,
                             f"{tk} crossed up (EMA 9 over EMA 21) but the robot passed: {fail}."):
                        bk['st']['skips'] += 1
                        _put_day(engine, book, today, state=bk['st'])
            for _x, tk, why in sorted(cands):
                if free <= 0 or len(bk['today']) >= TREND_MAX_DAY:
                    _note(engine, book, bk, today, clock, f"full:{tk}", 'SKIP', tk,
                          f"{tk} gave a buy signal but the robot passed: "
                          + ("all slots are full." if free <= 0 else f"it buys at most {TREND_MAX_DAY} a day."))
                    continue
                q = stocks[tk].q
                tg = round(q['ltp'] * (1 + TREND_TARGET / 100.0), 1)
                sp = round(q['ltp'] * (1 - TREND_STOP / 100.0), 1)
                if _buy(engine, book, bk, tk, q, now, why, tg, sp,
                        f"target {tg:g} (+{TREND_TARGET:g}%), stop {sp:g} (−{TREND_STOP:g}%), "
                        f"sell if the trend breaks, out before the close."):
                    traded = True
                    bk = _books(engine, now, reload=True)[book]
                    free -= 1

    for st in stocks.values():
        st.fresh = False
    if traded:
        _books(engine, now, reload=True)
        _snapshot_days(engine, now, final=False)
        _W['version'] += 1


def _snapshot_days(engine, now: datetime, final: bool) -> None:
    """Write today's row per robot: money now, trades and result today."""
    today = now.strftime('%Y-%m-%d')
    books = _books(engine, now)
    with engine.connect() as cx:
        rows = cx.execute(text(
            "SELECT book, COUNT(*), COALESCE(SUM(pnl), 0) FROM day_trades "
            "WHERE status = 'CLOSED' AND sell_date = :d GROUP BY book"), {'d': today}).fetchall()
    done = {r[0]: (int(r[1]), float(r[2])) for r in rows}
    ds30 = (_W['index'].get('DS30') or {}).get('pct')
    for book, bk in books.items():
        eq = _equity(bk)
        n, pnl = done.get(book, (0, 0.0))
        cols = {'cash': bk['cash'], 'holdings': eq - bk['cash'], 'equity': eq, 'trades': n, 'pnl': pnl,
                'ds30_pct': ds30, 'state': bk['st']}
        if final:
            cols['is_final'] = 1
        _put_day(engine, book, today, **cols)


def _wrap_day(engine, now: datetime) -> None:
    """After the close: one plain-words line per robot, and the day's final row."""
    today, clock = now.strftime('%Y-%m-%d'), now.strftime('%H:%M')
    if _W['wrapped'] == today:
        return
    for st in _W['stocks'].values():                        # the last forming bar is complete now
        if st.cur:
            _close_bar(st)
        st.fresh = False
    books = _books(engine, now, reload=True)
    with engine.connect() as cx:
        rows = cx.execute(text(
            "SELECT book, COUNT(*), COALESCE(SUM(pnl), 0), COALESCE(SUM(pnl > 0), 0) FROM day_trades "
            "WHERE status = 'CLOSED' AND sell_date = :d GROUP BY book"), {'d': today}).fetchall()
    done = {r[0]: (int(r[1]), float(r[2]), int(r[3])) for r in rows}
    quotes = {tk: st.q for tk, st in _W['stocks'].items() if _tradable(st.q)}
    for book, bk in books.items():
        eq = _equity(bk)
        chg = (eq / bk['start_cash'] - 1.0) * 100.0
        n, pnl, won = done.get(book, (0, 0.0, 0))
        if n:
            body = (f"{n} trade{'' if n == 1 else 's'} finished today ({won} won, {n - won} lost): "
                    f"{'+' if pnl >= 0 else '−'}{_tk(abs(pnl))} after costs.")
        elif bk['today']:
            body = (f"Bought {len(bk['today'])} today ({', '.join(sorted(bk['today']))}) and could not sell "
                    f"before the close.")
        elif book == 'DIP' and quotes:
            tk, q = min(quotes.items(), key=lambda kv: (kv[1]['low'] / kv[1]['ycp']) if kv[1]['low'] > 0 else 9)
            low = (q['low'] / q['ycp'] - 1.0) * 100.0
            body = (f"No trade today. The deepest fall was {tk} ({low:+.1f}% at its low); "
                    f"the robot waits for −{DIP_PCT:g}%.")
        elif book == 'TREND':
            ready = sum(1 for st in _W['stocks'].values() if len(st.c5) >= WARM_BARS)
            body = ("No trade today. No stock passed every check (fresh cross + price above the day's average "
                    "+ RSI + volume)." if ready else
                    "No trade today. Still collecting price bars: it needs about 2.5 hours of them before "
                    "its first signal.")
        else:
            body = "No trade today."
        left = len(bk['opens'])
        tail = (f" Still holding {left} unsold; unsold shares settle like a normal buy, so it sells them "
                f"two market days after the buy.") if left else ''
        _note(engine, book, bk, today, clock, 'eod', 'NOTE', None,
              f"Day end: {body} Worth {_tk(eq)} ({chg:+.1f}% since the start).{tail}")
    _snapshot_days(engine, now, final=True)
    _W['wrapped'] = today
    _W['version'] += 1


# ------------------------------------------------------------------------- #
# One look at the market
# ------------------------------------------------------------------------- #
def should_poll(now: datetime | None = None) -> bool:
    """Is a look at the feed worth it right now? (No requests at night or on closed days.)"""
    now = now or datetime.now(BD_TZ)
    m = now.hour * 60 + now.minute
    s = market_clock.session(now)
    if s['trading_day'] is None:                            # the feed has not spoken today
        return 9 * 60 + 30 <= m <= 15 * 60
    if not s['trading_day']:
        return False
    return s['open'] - 10 <= m < s['post'] + 10


def next_delay(now: datetime | None = None) -> float:
    """Seconds to sleep before the watcher looks again."""
    now = now or datetime.now(BD_TZ)
    m = now.hour * 60 + now.minute
    s = market_clock.session(now)
    if s['trading_day'] is None:
        if 9 * 60 + 30 <= m <= 15 * 60:
            return 60.0
        return float(min(1800, max(60, (9 * 60 + 30 - m) * 60))) if m < 9 * 60 + 30 else 1800.0
    if not s['trading_day']:
        return 1800.0
    if m < s['open'] - 10:
        return float(min(900, max(30, (s['open'] - 10 - m) * 60)))
    if m < s['post']:
        return float(POLL_SECS)
    if m < s['post'] + 10:
        return 60.0
    return 1800.0


def poll(engine, now: datetime | None = None, snap: dict | None = None) -> dict:
    """One tick: read the feed, update the bars, let the robots act.
    `snap` and `now` are injected by tests / replays."""
    now = now or datetime.now(BD_TZ)
    today = now.strftime('%Y-%m-%d')
    ensure_tables(engine)
    if snap is None:
        snap = fetch_snapshot()
    with _LOCK:
        _W['tick_at'] = now
        if snap is None:
            _W['ok'] = False
            _W['fails'] += 1
            if _W['date'] == today and _W['quotes_date'] == today:
                _act(engine, now)                           # time-based exits still run on the last prices
            return {'ok': False, 'why': 'feed unavailable'}
        try:
            market_clock.update_from_feed((snap.get('market') or {}).get('session'), now)
            date, quotes, index, breadth = _parse(snap)
        except Exception as e:
            _W['ok'] = False
            logger.error(f"day trader: could not read the feed: {e}")
            return {'ok': False, 'why': f"bad feed: {e}"}
        if not quotes:
            _W['ok'] = False
            return {'ok': False, 'why': 'no eligible stocks in the feed'}
        _W['ok'], _W['fails'] = True, 0
        _W['ticks'] += 1
        _W['version'] += 1
        _W['index'], _W['breadth'] = index, breadth

        if _W['date'] != today:                             # first look of a new day
            for st in _W['stocks'].values():
                if st.cur:
                    _close_bar(st)
                st.bar, st.saved, st.fresh = None, None, False
            _W['date'], _W['books'], _W['books_for'] = today, {}, None
        if not _W['warmed']:
            try:
                _warm(engine, today)
            except Exception as e:
                logger.error(f"day trader: warm-up failed (non-fatal): {e}")
            _W['warmed'] = True
        if _W['usual_for'] != today:
            try:
                _load_usual(engine, today)
            except Exception as e:
                logger.error(f"day trader: usual-range load failed (non-fatal): {e}")
        _accounts(engine, now)

        ph = market_clock.phase(now)
        live = bool(date == today and ph in ('open', 'post', 'closed'))
        if live and ph in ('open', 'post'):
            _ingest(engine, quotes, now, today)
            _W['quotes_date'] = date
            _act(engine, now)
        else:
            for tk, q in quotes.items():                    # show the latest prices, record nothing
                _W['stocks'][tk].q = q
            _W['quotes_date'] = date
        if date == today and ph in ('post', 'closed'):
            m = now.hour * 60 + now.minute
            if ph == 'closed' or m >= market_clock.session(now)['close'] + 2:
                _wrap_day(engine, now)
        return {'ok': True, 'date': date, 'phase': ph, 'ticks': _W['ticks']}


# ------------------------------------------------------------------------- #
# The page
# ------------------------------------------------------------------------- #
def _down(points: list, n: int = 48) -> list:
    """Thin a price line to at most n points (keeps the first and the last)."""
    if len(points) <= n:
        return [p[1] for p in points]
    step = (len(points) - 1) / (n - 1)
    return [points[int(round(i * step))][1] for i in range(n)]


def _stock_rows(now: datetime) -> list:
    s = market_clock.session(now)
    minute = now.hour * 60 + now.minute
    live = _W['quotes_date'] == now.strftime('%Y-%m-%d')
    frac = 1.0
    if live and market_clock.phase(now) == 'open':
        frac = min(max((minute - s['open']) / max(s['close'] - s['open'], 1), 0.05), 1.0)
    held = {}
    for b, bk in (_W['books'] or {}).items():
        for p in bk['opens']:
            held.setdefault(p['ticker'], []).append(b)
    out = []
    for tk, sector in ELIGIBLE.items():
        st = _W['stocks'][tk]
        q = st.q
        row = {'ticker': tk, 'sector': sector, 'traded': False, 'usual_range': _r(st.usual_range),
               'room': bool(st.usual_range is not None and st.usual_range >= TREND_ROOM),
               'held_by': held.get(tk, []), 'category': (q or {}).get('cat')}
        if q and q['ycp'] > 0:
            level = _dip_level(q['ycp'])
            row.update({'ycp': _r(q['ycp']), 'dip_level': _r(level, 1)})
        if _tradable(q):
            ind = st.ind or {}
            # DSE can report volume before value (val=0 early in the day): no VWAP then.
            vwap = (q['val'] * 1e6 / q['vol']) if q['val'] > 0 else None
            span = q['high'] - q['low']
            row.update({
                'traded': True, 'ltp': _r(q['ltp']), 'pct': _r(_pct(q)), 'open': _r(q['open']),
                'high': _r(q['high']), 'low': _r(q['low']),
                'range_pct': _r(span / q['ycp'] * 100.0),
                'pos': _r((q['ltp'] - q['low']) / span * 100.0, 0) if span > 0 else 50,
                'vwap': _r(vwap), 'vs_vwap': _r((q['ltp'] / vwap - 1.0) * 100.0) if vwap else None,
                'value_mn': _r(q['val']), 'trades': q['trades'],
                'pace': _r(q['val'] / (st.usual_value * frac), 1) if st.usual_value else None,
                'to_dip': _r((q['ltp'] / _dip_level(q['ycp']) - 1.0) * 100.0, 1),
                'trend': ('UP' if ind.get('up') else 'DOWN') if ind.get('up') is not None else None,
                'cross': ind.get('cross'), 'rsi': _r(ind.get('rsi'), 0),
                'ema9': _r(ind.get('ema9')), 'ema21': _r(ind.get('ema21')), 'bars': ind.get('bars') or len(st.c5),
                'spark': _down(st.spark) if _W['spark_date'] == _W['quotes_date'] else [],
            })
        out.append(row)
    return out


def _robot(engine, book: str, bk: dict, now: datetime) -> dict:
    cfg = BOOKS[book]
    today = now.strftime('%Y-%m-%d')
    closed = _trades(engine, 'CLOSED', book)
    positions, holdings = [], 0.0
    for p in bk['opens']:
        st = _W['stocks'].get(p['ticker'])
        q = st.q if st else None
        px = q['ltp'] if _tradable(q) else float(p['buy_price'])
        value = p['qty'] * px
        holdings += value
        net = value * (1 - FEE) - float(p['buy_cost'])        # what selling right now would leave
        positions.append({
            'id': int(p['id']), 'ticker': p['ticker'], 'sector': p.get('sector'), 'qty': int(p['qty']),
            'buy_price': _r(p['buy_price']), 'buy_time': p.get('buy_time'), 'buy_date': p['buy_date'],
            'buy_cost': _r(p['buy_cost']), 'price': _r(px), 'value': _r(value),
            'pnl': _r(net), 'pnl_pct': _r(net / float(p['buy_cost']) * 100.0),
            'target': _r(p.get('target'), 1), 'stop': _r(p.get('stop'), 1), 'why': p.get('why') or [],
            'practice': bool(p.get('practice')),
        })
    equity = bk['cash'] + holdings
    wins = [t for t in closed if float(t['pnl'] or 0) > 0]
    losses = [t for t in closed if float(t['pnl'] or 0) <= 0]
    realized = sum(float(t['pnl'] or 0) for t in closed)
    fees = (sum(float(t['buy_fee'] or 0) + float(t['sell_fee'] or 0) for t in closed)
            + sum(float(p['buy_fee'] or 0) for p in bk['opens']))
    today_done = [t for t in closed if str(t['sell_date'])[:10] == today]

    def avg(xs):
        return round(sum(xs) / len(xs), 2) if xs else None

    with engine.connect() as cx:
        days = cx.execute(text(
            "SELECT date, equity, trades, pnl, ds30_pct FROM day_days WHERE book = :b AND equity IS NOT NULL "
            "ORDER BY date"), {'b': book}).fetchall()
        log = cx.execute(text(
            "SELECT id, date, time, kind, ticker, text, detail FROM day_log WHERE book = :b "
            "ORDER BY id DESC LIMIT 300"), {'b': book}).fetchall()
    diary = []
    for r in log:
        try:
            det = json.loads(r[6]) if r[6] else {}
        except ValueError:
            det = {}
        diary.append({'id': int(r[0]), 'date': str(r[1])[:10], 'time': r[2], 'kind': r[3], 'ticker': r[4],
                      'text': r[5], 'pnl': _r(det.get('pnl'))})
    return {
        'book': book, 'name': cfg['name'], 'emoji': cfg['emoji'], 'line': cfg['line'], 'rules': cfg['rules'],
        'tested': cfg['tested'],
        'account': {
            'start_cash': bk['start_cash'], 'started_on': bk['started_on'], 'cash': _r(bk['cash']),
            'holdings': _r(holdings), 'equity': _r(equity), 'pnl': _r(equity - bk['start_cash']),
            'pnl_pct': _r((equity / bk['start_cash'] - 1.0) * 100.0), 'realized': _r(realized),
            'fees': _r(fees), 'slots': SLOTS, 'slots_used': len(bk['opens']),
        },
        'today': {'trades': len(today_done), 'pnl': _r(sum(float(t['pnl'] or 0) for t in today_done)),
                  'bought': len(bk['today'])},
        'stats': {
            'closed': len(closed), 'wins': len(wins), 'losses': len(losses),
            'win_rate': round(len(wins) / len(closed) * 100.0, 0) if closed else None,
            'avg_pct': avg([float(t['pnl_pct'] or 0) for t in closed]),
            'avg_win_pct': avg([float(t['pnl_pct'] or 0) for t in wins]),
            'avg_loss_pct': avg([float(t['pnl_pct'] or 0) for t in losses]),
        },
        'positions': positions,
        'trades': [{
            'id': int(t['id']), 'ticker': t['ticker'], 'qty': int(t['qty']), 'buy_price': _r(t['buy_price']),
            'buy_time': t.get('buy_time'), 'sell_price': _r(t['sell_price']), 'sell_time': t.get('sell_time'),
            'date': str(t['sell_date'])[:10], 'pnl': _r(t['pnl']), 'pnl_pct': _r(t['pnl_pct']),
            'minutes': t.get('minutes_held'), 'sell_code': t.get('sell_code'),
            'sell_label': SELL_LABEL.get(t.get('sell_code'), 'Sold'), 'why': t.get('why') or [],
            'practice': bool(t.get('practice')),
        } for t in closed],
        'curve': [{'date': str(d[0])[:10], 'equity': _r(d[1]), 'trades': int(d[2] or 0), 'pnl': _r(d[3]),
                   'ds30_pct': _r(d[4])} for d in days],
        'diary': diary,
    }


def status(engine, now: datetime | None = None) -> dict:
    """Everything the /netting page shows. Rebuilt only when a tick or a trade changed something."""
    now = now or datetime.now(BD_TZ)
    ensure_tables(engine)
    with _LOCK:
        key = (_W['version'], now.strftime('%Y-%m-%d %H:%M'))
        if _W['payload'] is not None and _W['payload_key'] == key:
            return _W['payload']
        books = _books(engine, now)
        today = now.strftime('%Y-%m-%d')
        rows = _stock_rows(now)
        traded = [r for r in rows if r.get('traded')]
        start = datetime.strptime(NETTING_START, '%Y-%m-%d').date()
        payload = {
            'updated_at': _stamp(now),
            'tick_at': _W['tick_at'].strftime('%H:%M:%S') if _W['tick_at'] else None,
            'feed_ok': _W['ok'], 'as_of': _W['quotes_date'], 'live': bool(_W['quotes_date'] == today
                                                                          and market_clock.phase(now) in ('open', 'post')),
            'clock': market_clock.public(now),
            'netting': {'start': NETTING_START, 'started': today >= NETTING_START,
                        'days_to': max((start - now.date()).days, 0), 'count': len(ELIGIBLE)},
            'market': {
                'ds30': (_W['index'].get('DS30') or {}).get('value'),
                'ds30_pct': (_W['index'].get('DS30') or {}).get('pct'),
                'dsex_pct': (_W['index'].get('DSEX') or {}).get('pct'),
                'up': sum(1 for r in traded if (r.get('pct') or 0) > 0),
                'down': sum(1 for r in traded if (r.get('pct') or 0) < 0),
                'flat': sum(1 for r in traded if (r.get('pct') or 0) == 0),
            },
            'stocks': rows,
            'robots': [_robot(engine, b, books[b], now) for b in BOOKS],
            'study': STUDY,
            'rules': {'fee_pct': FEE * 100.0, 'round_trip_pct': FEE * 200.0, 'slots': SLOTS, 'dip_pct': DIP_PCT,
                      'poll_secs': POLL_SECS, 'bar_min': BAR, 'room_pct': TREND_ROOM,
                      'exit_at': market_clock.fmt(market_clock.session(now)['close'] - EXIT_LEAD)},
        }
        _W['payload'], _W['payload_key'] = payload, key
        return payload
