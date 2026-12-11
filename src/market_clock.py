"""DSE session clock — today's opening and closing times, read from DSE's own feed.

DSE changes its hours a few times a year (Ramadan, energy saving; from 7 Dec
2026 it trades 10:00–14:20 with a closing session to 14:30). The old hard-coded
times went stale: scans stopped at 13:56 and the "final" scrape ran at 14:05,
before the market had closed, so the stored closing prices were wrong.

Everything that needs a time of day asks this module. The price watcher
(src/day_trader.py) feeds it from the `session` block of every snapshot; with
no feed it falls back to the current published hours and "Sunday–Thursday".
"""
from __future__ import annotations

import threading
from datetime import datetime

import pytz

BD_TZ = pytz.timezone('Asia/Dhaka')

DEFAULT_OPEN = 10 * 60          # 10:00
DEFAULT_CLOSE = 14 * 60 + 20    # 14:20  end of normal trading
DEFAULT_POST = 14 * 60 + 30     # 14:30  end of the closing-price session
CALL_LEAD = 32                  # the closing call is the first scan this many minutes before the close

_LOCK = threading.Lock()
_S: dict = {'date': None, 'trading_day': None, 'open': DEFAULT_OPEN, 'close': DEFAULT_CLOSE,
            'post': DEFAULT_POST, 'source': 'default', 'next_date': None}


def _hm(s) -> int | None:
    """'14:20' -> 860."""
    try:
        h, m = str(s).split(':')[:2]
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return None


def update_from_feed(session: dict | None, now: datetime | None = None) -> None:
    """Take the `market.session` block of a DSE snapshot."""
    if not isinstance(session, dict):
        return
    now = now or datetime.now(BD_TZ)
    today = now.strftime('%Y-%m-%d')
    if str(session.get('date') or '')[:10] != today:
        return                                              # a stale (cached) feed says nothing about today
    plan = session.get('today') if isinstance(session.get('today'), dict) else None
    trading = bool(session.get('tradingDay')) or bool(plan and str(plan.get('date') or '')[:10] == today)
    new = {'date': today, 'trading_day': trading, 'open': DEFAULT_OPEN, 'close': DEFAULT_CLOSE,
           'post': DEFAULT_POST, 'source': 'feed', 'next_date': None}
    if trading and plan:
        o, c = _hm(plan.get('opening')), _hm(plan.get('closing'))
        p = _hm(plan.get('postClosing'))
        if o is not None and c is not None and 0 < o < c:
            new['open'], new['close'] = o, c
            new['post'] = p if (p is not None and p >= c) else c + 10
    nxt = session.get('next')
    if isinstance(nxt, dict) and nxt.get('date'):
        new['next_date'] = str(nxt['date'])[:10]
    with _LOCK:
        _S.update(new)


def session(now: datetime | None = None) -> dict:
    """Today's session. `trading_day` is None when the feed has not spoken today."""
    now = now or datetime.now(BD_TZ)
    today = now.strftime('%Y-%m-%d')
    with _LOCK:
        s = dict(_S)
    if s['date'] != today:
        s = {'date': today, 'trading_day': None, 'open': DEFAULT_OPEN, 'close': DEFAULT_CLOSE,
             'post': DEFAULT_POST, 'source': 'default', 'next_date': None}
    return s


def is_trading_day(now: datetime | None = None) -> bool:
    now = now or datetime.now(BD_TZ)
    s = session(now)
    if s['trading_day'] is not None:
        return bool(s['trading_day'])
    return now.weekday() not in (4, 5)                      # Friday, Saturday


def phase(now: datetime | None = None) -> str:
    """'off' (no market today) · 'pre' · 'open' · 'post' (closing-price session) · 'closed'."""
    now = now or datetime.now(BD_TZ)
    if not is_trading_day(now):
        return 'off'
    s, m = session(now), now.hour * 60 + now.minute
    if m < s['open']:
        return 'pre'
    if m < s['close']:
        return 'open'
    if m < s['post']:
        return 'post'
    return 'closed'


def closing_call_min(now: datetime | None = None) -> int:
    """Minute of the day from which a scan counts as the closing call."""
    return session(now)['close'] - CALL_LEAD


def fmt(minute: int) -> str:
    """860 -> '2:20 PM'."""
    h, m = divmod(int(minute), 60)
    return f"{(h - 1) % 12 + 1}:{m:02d} {'AM' if h < 12 else 'PM'}"


def call_text(now: datetime | None = None) -> str:
    """The closing call as people say it: '1:50 PM' (rounded to five minutes)."""
    return fmt(int(round(closing_call_min(now) / 5.0)) * 5)


def close_text(now: datetime | None = None) -> str:
    return fmt(session(now)['close'])


def window_text(now: datetime | None = None) -> str:
    """'1:50–2:20 PM' — the last half hour, the tested time to act."""
    a, b = call_text(now), close_text(now)
    if a[-2:] == b[-2:]:
        a = a[:-3]
    return f"{a}–{b}"


def public(now: datetime | None = None) -> dict:
    """For the pages."""
    now = now or datetime.now(BD_TZ)
    s = session(now)
    return {'date': s['date'], 'trading_day': is_trading_day(now), 'phase': phase(now),
            'open': fmt(s['open']), 'close': fmt(s['close']), 'post': fmt(s['post']),
            'closing_call': call_text(now), 'window': window_text(now), 'source': s['source'],
            'next_date': s['next_date']}
