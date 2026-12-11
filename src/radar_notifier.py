"""Buy Radar emails — tells the owner what to buy, and when the list changes.

DSE's hours come from src/market_clock.py (10:00 -> 14:20 since 7 Dec 2026).
The radar is rescanned after every 8-minute scrape,
and this module decides whether that scan is worth an email:

  MORNING BRIEF   first scan at/after 10:30 — the opening half hour has settled.
                  An early look: the market light + the whole buy list (every
                  buy-grade stock — there is no cap on how many).
  NEW BUYS        names that were NOT in any earlier email today join the buy
                  list, clear the bar with room to spare, and are still there
                  on the NEXT scan (two scans in a row). All new names go in
                  one email; emails are at least 30 minutes apart.
  LIGHT CHANGE    the market light flips (e.g. GREEN -> RED = stop buying) and
                  holds for two scans.
  CLOSING CALL    first scan in the last half hour (market_clock.closing_call_min,
                  ~13:50) — the list to act on. The model was
                  trained on closing prices, and buying near the close was the
                  best-tested entry.
  AFTER CLOSE     only if the final prices put a brand-new name on the
                  buy list (for tomorrow morning).
  REVERSAL SIGNAL the dashboard's reversal signal (deeply oversold + first green
                  day on volume) fires on a stock. Sent IMMEDIATELY — no waiting
                  for a second scan, no 30-minute spacing — with a loud subject,
                  once per stock per day. Because an intraday fire can fade
                  before the close, the closing call reports which are still on.

False-signal guards: no BUY wording unless the light is GREEN; intraday changes
need two consecutive scans; thin and limit-up-locked stocks never rank.

State lives in SQLite (radar_state / radar_alert_log / radar_picks_log) so a
restart mid-session never double-sends. Sending uses the Resend REST API —
the same service + key as the owner's portfolio site (RESEND_API_KEY in .env).
"""
from __future__ import annotations

import html as _html
import json
import logging
import os
from datetime import datetime, timedelta

import pandas as pd
import pytz
import requests
from sqlalchemy import text

from src import market_clock

logger = logging.getLogger(__name__)

BD_TZ = pytz.timezone('Asia/Dhaka')
RESEND_URL = 'https://api.resend.com/emails'

MORNING_MIN = 10 * 60 + 30
CONFIRM_SCANS = 2
MIN_GAP_MIN = 30
# An intraday newcomer must clear the score bar by this margin before it earns
# its own email, so names flickering around the cut-off don't spam the inbox.
# (They still appear in the closing call if they finish above the bar.)
NEW_MARGIN = 2.0
FULL_CARDS = 5                # first N get the full write-up; the rest one line each

_DOT = {'GREEN': '🟢', 'AMBER': '🟡', 'RED': '🔴'}
_COLOR = {'GREEN': '#059669', 'AMBER': '#d97706', 'RED': '#dc2626'}
_SETUP = {'COIL': 'Coil', 'REBOUND': 'Rebound', 'MOMENTUM': 'Momentum', 'OTHER': 'Mixed'}


# ------------------------------------------------------------------------- #
# Storage
# ------------------------------------------------------------------------- #
def ensure_tables(engine) -> None:
    with engine.begin() as cx:
        cx.execute(text("""CREATE TABLE IF NOT EXISTS radar_state (
            day TEXT PRIMARY KEY, state TEXT NOT NULL, updated_at TEXT)"""))
        cx.execute(text("""CREATE TABLE IF NOT EXISTS radar_alert_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, kind TEXT, sent_at TEXT,
            light TEXT, tickers TEXT, subject TEXT, ok INTEGER, error TEXT)"""))
        cx.execute(text("""CREATE TABLE IF NOT EXISTS radar_picks_log (
            day TEXT NOT NULL, ticker TEXT NOT NULL, rank INTEGER, score REAL, price REAL,
            light TEXT, setup TEXT, stop REAL, hold_until TEXT,
            PRIMARY KEY (day, ticker))"""))


def _load_state(engine, day: str) -> dict:
    with engine.begin() as cx:
        row = cx.execute(text("SELECT state FROM radar_state WHERE day = :d"), {'d': day}).fetchone()
    st = json.loads(row[0]) if row else {}
    st.setdefault('streak', {})
    st.setdefault('emailed', [])
    st.setdefault('kinds', [])
    st.setdefault('light', None)
    st.setdefault('light_streak', 0)
    st.setdefault('light_emailed', None)
    st.setdefault('last_sent_min', None)
    st.setdefault('reversals', {})       # ticker -> {'at': 'HH:MM', 'price': x} (already emailed)
    st.setdefault('rev_now', [])         # tickers firing on the latest scan
    return st


def _save_state(engine, day: str, st: dict) -> None:
    with engine.begin() as cx:
        cx.execute(text("DELETE FROM radar_state WHERE day = :d"), {'d': day})
        cx.execute(text("INSERT INTO radar_state (day, state, updated_at) VALUES (:d, :s, :u)"),
                   {'d': day, 's': json.dumps(st), 'u': datetime.now(BD_TZ).isoformat(timespec='seconds')})


def _log_alert(engine, day, kind, light, tickers, subject, ok, error=None) -> None:
    with engine.begin() as cx:
        cx.execute(text("INSERT INTO radar_alert_log (day, kind, sent_at, light, tickers, subject, ok, error) "
                        "VALUES (:day, :kind, :at, :light, :tk, :sub, :ok, :err)"),
                   {'day': day, 'kind': kind, 'at': datetime.now(BD_TZ).isoformat(timespec='seconds'),
                    'light': light, 'tk': ','.join(tickers), 'sub': subject, 'ok': 1 if ok else 0,
                    'err': (error or '')[:500]})


def log_picks(engine, result: dict) -> int:
    """Record the day's final top picks (idempotent) — the live track record."""
    ensure_tables(engine)
    day, light = result.get('as_of'), (result.get('light') or {}).get('state')
    picks = result.get('picks') or []
    if not day:
        return 0
    with engine.begin() as cx:
        cx.execute(text("DELETE FROM radar_picks_log WHERE day = :d"), {'d': day})
        for p in picks:
            cx.execute(text("INSERT INTO radar_picks_log (day, ticker, rank, score, price, light, setup, stop, hold_until) "
                            "VALUES (:day, :tk, :rk, :sc, :px, :li, :su, :st, :hu)"),
                       {'day': day, 'tk': p['ticker'], 'rk': p.get('pos', p['rank']), 'sc': p['score'], 'px': p['price'],
                        'li': light, 'su': p['setup'], 'st': p['stop'], 'hu': p['hold_until']})
    return len(picks)


def recent_picks(engine, days: int = 25) -> list:
    """Past days' logged picks with their move since the pick-day close."""
    try:
        ensure_tables(engine)
        log = pd.read_sql_query(text(
            "SELECT day, ticker, rank, score, price, light, setup FROM radar_picks_log "
            "WHERE day IN (SELECT DISTINCT day FROM radar_picks_log ORDER BY day DESC LIMIT :n) "
            "ORDER BY day DESC, rank"), engine, params={'n': days})
        if log.empty:
            return []
        last = pd.read_sql_query(text(
            "SELECT ticker, close FROM stock_data WHERE date = (SELECT MAX(date) FROM stock_data) "
            "AND close > 0"), engine)
        px = dict(zip(last['ticker'].astype(str), last['close'].astype(float)))
        out = []
        for day, g in log.groupby('day', sort=False):
            picks = []
            for r in g.itertuples(index=False):
                now_px = px.get(str(r.ticker))
                chg = (now_px / r.price - 1.0) * 100 if now_px and r.price else None
                picks.append({'ticker': r.ticker, 'price': r.price, 'now': now_px,
                              'chg_pct': round(chg, 1) if chg is not None else None,
                              'setup': r.setup})
            vals = [p['chg_pct'] for p in picks if p['chg_pct'] is not None]
            out.append({'day': day, 'light': g['light'].iloc[0], 'picks': picks,
                        'avg_pct': round(sum(vals) / len(vals), 1) if vals else None})
        return out
    except Exception as e:                                   # never break the page
        logger.warning(f"recent_picks failed: {e}")
        return []


# ------------------------------------------------------------------------- #
# Email
# ------------------------------------------------------------------------- #
def email_configured() -> bool:
    return bool(os.environ.get('RESEND_API_KEY') and os.environ.get('RADAR_EMAIL_TO'))


def send_email(subject: str, html: str, text_body: str, to: str | None = None) -> tuple:
    """Send through Resend. `to` defaults to the owner (RADAR_EMAIL_TO); the sell
    plan passes each holder's own address."""
    key = os.environ.get('RESEND_API_KEY')
    to = to or os.environ.get('RADAR_EMAIL_TO')
    if not key or not to:
        return False, 'RESEND_API_KEY / RADAR_EMAIL_TO not set'
    sender = os.environ.get('RADAR_EMAIL_FROM', 'DSE Buy Radar <onboarding@resend.dev>')
    try:
        r = requests.post(RESEND_URL, timeout=25,
                          headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json',
                                   'User-Agent': 'dse-buy-radar/1.0'},
                          json={'from': sender, 'to': [a.strip() for a in to.split(',') if a.strip()],
                                'subject': subject, 'html': html, 'text': text_body})
        if r.status_code >= 300:
            return False, f'{r.status_code}: {r.text[:300]}'
        return True, None
    except Exception as e:
        return False, str(e)


def _nice_date(d: str) -> str:
    try:
        return datetime.strptime(d, '%Y-%m-%d').strftime('%a %d %b').replace(' 0', ' ')
    except Exception:
        return d


def next_session(d: str) -> str:
    """Next DSE trading day after `d` (Sun-Thu; public holidays not known)."""
    x = datetime.strptime(d, '%Y-%m-%d') + timedelta(days=1)
    while x.weekday() in (4, 5):
        x += timedelta(days=1)
    return x.strftime('%Y-%m-%d')


def _track_lines(tr: dict | None) -> list:
    if not tr or not tr.get('buys'):
        return []
    p, m = tr['buys'], tr.get('market') or {}
    bad = [r for r in tr.get('by_year', []) if r['buys'].get('n') and r['buys']['avg'] < 0]
    lines = [
        f"Buy-list stocks like these: about half made money ({p['win']:.1f}%).",
        f"Average winner {p['avg_win']:+.0f}%, average loser {p['avg_loss']:+.0f}%.",
        f"Average per trade: {p['avg']:+.1f}% after costs. A random stock: {m.get('avg', 0):+.1f}%.",
    ]
    f5 = tr.get('buys_first5') or {}
    if f5.get('n'):
        lines.append(f"The first 5 on the list did best: {f5['avg']:+.1f}% per trade.")
    if bad:
        lines.append(f"It still lost money in {', '.join(r['year'] for r in bad)}. An edge, not a promise.")
    return lines


def _turnover(v) -> str:
    if not v:
        return '—'
    return f"{v / 1e7:.1f} cr" if v >= 1e7 else f"{v / 1e5:.0f} lakh"


def _name_list(names: list, limit: int = 6) -> str:
    return ', '.join(names[:limit]) + (f" +{len(names) - limit} more" if len(names) > limit else '')


def build_email(result: dict, kind: str, ctx: dict | None = None) -> tuple:
    """(subject, html, text) for one radar email. Lists EVERY buy-grade stock."""
    ctx = ctx or {}
    now = ctx.get('now') or datetime.now(BD_TZ)
    light = result['light']
    state = light['state']
    dot, color = _DOT[state], _COLOR[state]
    picks = result.get('picks') or []
    tickers = [p['ticker'] for p in picks]
    n = len(picks)
    clock = now.strftime('%I:%M %p').lstrip('0')
    app_url = os.environ.get('APP_URL', 'https://dse-sniper.maksudul.com').rstrip('/')
    new = ctx.get('new') or []
    buy_on = state == 'GREEN' and n > 0
    if buy_on:
        gist = f"{n} to buy: {_name_list(tickers)}"
    elif state == 'GREEN':
        gist = "Green light, but no stock is strong enough"
    elif state == 'RED':
        gist = "No new buys"
    else:
        gist = "Careful — no clear buys"

    if kind == 'morning':
        head = f"Morning brief · {clock}"
        subject = f"{dot} Buy Radar {clock} — {gist}"
        lead = ("Early look — the opening half hour has settled. "
                f"The <b>closing call (~{market_clock.call_text()})</b> is the one to act on.")
    elif kind == 'update':
        head = f"New on the buy list · {clock}"
        subject = f"{dot} {len(new)} new to buy {clock} — {_name_list(new)}"
        lead = (f"<b>{', '.join(new)}</b> joined the buy list and held there for two scans in a row. "
                f"Full list below ({n} now).")
    elif kind == 'light':
        head = f"Market light changed · {clock}"
        subject = f"{dot} Market light is now {state} — " + (
            "buying is ON" if state == 'GREEN' else "stop new buys" if state == 'RED' else "be careful")
        lead = (f"The light changed from <b>{ctx.get('prev_light') or '—'}</b> to <b>{state}</b> "
                f"and held for two scans.")
    elif kind == 'closing':
        head = f"Closing call · {clock}"
        subject = f"{dot} Closing call {clock} — {gist}"
        lead = ("<b>This is the list to act on.</b> About 25 minutes left to place orders."
                if buy_on else "Final look for today.")
    elif kind == 'afterclose':
        head = "After close"
        subject = f"{dot} After close — new for tomorrow: {_name_list(new)}"
        lead = (f"Final prices put <b>{', '.join(new)}</b> on the buy list. "
                f"Buy tomorrow morning if you want them.")
    else:                                                   # 'preview' / 'manual'
        nxt = next_session(result['as_of'])
        head = f"Buy list for {_nice_date(nxt)}"
        subject = f"{dot} Buy Radar for {_nice_date(nxt)} — {gist}"
        lead = (f"Based on the <b>{_nice_date(result['as_of'])}</b> close."
                + ("" if result.get('intraday') else " This is the list for the next session."))

    bits = []
    if ctx.get('kept'):
        bits.append(f"Still in: <b>{_name_list(ctx['kept'], 12)}</b>")
    if new and kind == 'closing':
        bits.append(f"New since the last email: <b>{_name_list(new, 12)}</b>")
    if ctx.get('dropped'):
        bits.append(f"Dropped out: {_name_list(ctx['dropped'], 12)}")
    changes = (f"<p style='margin:8px 0 0;font-size:13px;color:#374151'>{' · '.join(bits)}</p>"
               if bits else '')
    if ctx.get('rev_on') or ctx.get('rev_faded'):
        rb = []
        if ctx.get('rev_on'):
            rb.append(f"still on: <b>{_name_list(ctx['rev_on'], 12)}</b>")
        if ctx.get('rev_faded'):
            rb.append(f"faded (ignore): {_name_list(ctx['rev_faded'], 12)}")
        changes += (f"<p style='margin:8px 0 0;font-size:13px;color:#6d28d9'>🚨 Today's reversal signals — "
                    f"{' · '.join(rb)}</p>")

    def badge(txt, bg, fg):
        return (f"<span style='background:{bg};color:{fg};font-size:10px;padding:1px 5px;"
                f"border-radius:3px;margin-left:4px'>{txt}</span>")

    cards, lines = [], []
    for p in picks:
        day_pct = p.get('day_pct')
        tags = (badge('NEW', '#dcfce7', '#166534') if p['ticker'] in new else '') + ''.join(
            badge(f, '#fee2e2', '#991b1b') for f in (p.get('flags') or []))
        meta = (f"Score {p['score']:.0f} · win chance {p.get('win_pct') or 0:.0f}% · "
                f"{_SETUP.get(p['setup'], p['setup'])}"
                + (f" · {_html.escape(p['sector'])}" if p.get('sector') else '')
                + f" · trades {_turnover(p.get('turnover20'))}/day")
        if p.get('pos', 99) <= FULL_CARDS:
            why = ' · '.join(_html.escape(w) for w in (p.get('why') or [])[:3]) or '—'
            caution = (f"<div style='color:#b45309;font-size:12px'>Watch: {_html.escape(p['caution'])}</div>"
                       if p.get('caution') else '')
            cards.append(f"""
<tr><td style="padding:10px 12px;border-bottom:1px solid #e5e7eb">
  <div style="font-size:16px;font-weight:700;color:#111827">{p.get('pos', p['rank'])}. {_html.escape(p['ticker'])}
    <span style="font-weight:400;color:#6b7280;font-size:13px">{p['price']} Tk{f" ({day_pct:+.1f}% today)" if day_pct is not None else ''}</span>{tags}</div>
  <div style="font-size:12px;color:#6b7280;margin:2px 0">{meta}</div>
  <div style="font-size:13px;color:#374151">{why}</div>{caution}
  <div style="font-size:12px;color:#6b7280;margin-top:3px">Stop <b>{p['stop']}</b> (−15%) · Hold until <b>{_nice_date(p['hold_until'])}</b></div>
</td></tr>""")
        else:
            first_why = _html.escape((p.get('why') or ['—'])[0])
            lines.append(f"""
<tr><td style="padding:7px 12px;border-bottom:1px solid #e5e7eb;font-size:13px;color:#374151">
  <b style="color:#111827">{p.get('pos', p['rank'])}. {_html.escape(p['ticker'])}</b> {p['price']} Tk{tags}
  <span style="color:#6b7280">· score {p['score']:.0f} · {_SETUP.get(p['setup'], p['setup'])} · stop {p['stop']} · {first_why}</span>
</td></tr>""")

    if buy_on:
        list_title = f"Buy list — {n} stock{'s' if n != 1 else ''}" + (
            f" (first {FULL_CARDS} are the strongest)" if n > FULL_CARDS else '')
    elif n:
        list_title = f"Best ranked — WATCH ONLY, do not buy yet ({n})"
    else:
        list_title = "No stock clears the bar today"
    table = (f"<table style='width:100%;border-collapse:collapse;border:1px solid #e5e7eb'>"
             f"{''.join(cards)}{''.join(lines)}</table>") if n else (
        "<p style='font-size:13px;color:#374151;margin:4px 0'>Nothing is strong enough to buy. "
        "That is a result too — keep your cash for a better day.</p>")
    sector_note = (f"<p style='margin:8px 0 0;font-size:12px;color:#b45309'>⚠ {_html.escape(result['sector_note'])}</p>"
                   if result.get('sector_note') and buy_on else '')
    # Why a high-ranked name is NOT on the list — so a short list is never a mystery.
    stocks = result.get('stocks') or []
    skipped_z = [s['ticker'] for s in stocks if s.get('verdict') == 'SKIP_Z']
    near = [s['ticker'] for s in stocks if s.get('verdict') == 'NEAR']
    left_out = []
    if state == 'GREEN':
        if skipped_z:
            left_out.append(f"Scored high but skipped — Z-category (junk board): {_name_list(skipped_z, 8)}")
        if near:
            left_out.append(f"Just under the bar — watch, don't buy: {_name_list(near, 8)}")
    left_out_html = ''.join(
        f"<p style='margin:6px 0 0;font-size:12px;color:#6b7280'>{_html.escape(x)}</p>" for x in left_out)
    note_html = (f"<p style='margin:8px 0 0;font-size:13px;color:#374151;background:#f3f4f6;"
                 f"padding:8px 10px;border-radius:6px'>{_html.escape(ctx['note'])}</p>"
                 if ctx.get('note') else '')

    checks = ''.join(
        f"<div style='font-size:12px;color:#374151'>{'✅' if c['ok'] else '❌'} {_html.escape(c['label'])} "
        f"<span style='color:#6b7280'>— {_html.escape(c['detail'])}</span></div>" for c in light.get('checks', []))
    track_lines = _track_lines(result.get('track_record'))
    track = ''.join(f"<li>{_html.escape(t)}</li>" for t in track_lines)
    plan = [
        ("Put the same amount in each one you buy. Can't buy them all? Start from the top."
         if buy_on else "No new buys until the light is green and a stock clears the bar."),
        "These are mostly small stocks — keep each buy small next to its daily trading.",
        f"Best time to buy: {market_clock.window_text()}, or the next morning.",
        "Hold about 30 trading days (6 weeks). Let winners run.",
        "Sell early only if the price falls to the stop (−15%).",
        "Add each buy on the dashboard — it tracks the sell date, target and stop, and emails you.",
    ]
    plan_html = ''.join(f"<li>{_html.escape(x)}</li>" for x in plan)

    html = f"""<div style="font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;max-width:580px;margin:0 auto;color:#111827">
<div style="background:{color};color:#fff;padding:14px 16px;border-radius:8px 8px 0 0">
  <div style="font-size:12px;opacity:.9">DSE Buy Radar · {_html.escape(head)}</div>
  <div style="font-size:19px;font-weight:700;margin-top:2px">{dot} {_html.escape(light['title'])}</div>
</div>
<div style="border:1px solid #e5e7eb;border-top:0;border-radius:0 0 8px 8px;padding:14px 16px">
  <p style="margin:0;font-size:14px">{lead}</p>{note_html}{changes}
  <div style="margin:10px 0 0">{checks}</div>
  <h3 style="margin:16px 0 4px;font-size:14px;color:{color}">{list_title}</h3>
  {table}{sector_note}{left_out_html}
  <h3 style="margin:16px 0 4px;font-size:14px">How to trade it</h3>
  <ul style="margin:0;padding-left:18px;font-size:13px;color:#374151;line-height:1.5">{plan_html}</ul>
  <h3 style="margin:16px 0 4px;font-size:14px">Honest numbers (tested 2018–2026 on data the model never saw)</h3>
  <ul style="margin:0;padding-left:18px;font-size:13px;color:#374151;line-height:1.5">{track}</ul>
  <p style="margin:16px 0 0"><a href="{app_url}/radar" style="background:#111827;color:#fff;text-decoration:none;padding:8px 14px;border-radius:6px;font-size:13px">Open Buy Radar</a></p>
  <p style="margin:12px 0 0;font-size:11px;color:#9ca3af">Prices as of {_html.escape(result['as_of'])}{' (live, session in progress)' if result.get('intraday') else ''}. Not financial advice — a tested ranking, not a guarantee.</p>
</div></div>"""

    t = [f"DSE Buy Radar - {head}", f"{state}: {light['title']}", '', list_title + ':']
    for p in picks:
        t.append(f"{p.get('pos', p['rank'])}. {p['ticker']}  {p['price']} Tk  score {p['score']:.0f}  "
                 f"[{_SETUP.get(p['setup'], p['setup'])}]  stop {p['stop']}  hold until {p['hold_until']}")
        if p.get('why') and p.get('pos', 99) <= FULL_CARDS:
            t.append('   ' + ' / '.join(p['why'][:3]))
    if result.get('sector_note') and buy_on:
        t.append('! ' + result['sector_note'])
    t += left_out
    if ctx.get('note'):
        t += ['', ctx['note']]
    t += ['', 'How to trade it:'] + [f"- {x}" for x in plan]
    t += ['', 'Honest numbers:'] + [f"- {x}" for x in track_lines]
    t += ['', f"{app_url}/radar"]
    return subject, html, '\n'.join(t)


def send_brief(engine, result: dict, kind: str = 'manual', ctx: dict | None = None) -> dict:
    """Build + send one email and log it. Returns {'ok', 'subject', 'error'}."""
    ensure_tables(engine)
    subject, html, text_body = build_email(result, kind, ctx)
    ok, err = send_email(subject, html, text_body)
    _log_alert(engine, result.get('as_of'), kind, result['light']['state'],
               [p['ticker'] for p in result.get('picks') or []], subject, ok, err)
    if ok:
        logger.info(f"radar email sent [{kind}]: {subject}")
    else:
        logger.error(f"radar email FAILED [{kind}]: {err}")
    return {'ok': ok, 'subject': subject, 'error': err}


# ------------------------------------------------------------------------- #
# Reversal signals — emailed the moment they fire
# ------------------------------------------------------------------------- #
def reversal_grade(c: dict | None) -> tuple:
    """(grade A-D, score 0-100). Python port of frontend/app/components/
    reversalGrade.ts — keep the two in sync."""
    c = c or {}
    pts = mx = 0

    def num(k):
        v = c.get(k)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    pts += 25 if c.get('deep_value') is True else 0
    mx += 25
    r = num('rsi')
    if r is not None:
        pts += 28 if r < 20 else 18 if r < 25 else 8 if r < 30 else 0
        mx += 28
    d = num('dist50')
    if d is not None:
        pts += 22 if d <= -25 else 14 if d <= -15 else 6 if d <= -8 else 0
        mx += 22
    x = num('ret5')
    if x is not None:
        pts += 15 if x <= -12 else 10 if x <= -7 else 4 if x <= -3 else 0
        mx += 15
    v = num('rvol')
    if v is not None:
        pts += 10 if v >= 2.5 else 6 if v >= 1.5 else 0
        mx += 10
    score = round(pts / mx * 100) if mx else 0
    return ('A' if score >= 70 else 'B' if score >= 50 else 'C' if score >= 30 else 'D'), score


def current_reversals(engine, day: str | None = None) -> list:
    """Stocks whose reversal signal is ON in the latest analysis (signals_today),
    best grade first. `day` keeps only rows priced on that date."""
    try:
        df = pd.read_sql_query(text(
            "SELECT ticker, date, close, price_change_pct, is_fresh_reversal, reversal_checks "
            "FROM signals_today WHERE reversal_signal = 1"), engine)
    except Exception as e:
        logger.debug(f"current_reversals: {e}")
        return []
    out = []
    for r in df.itertuples(index=False):
        d = str(r.date)[:10]
        if day and d != day:
            continue
        try:
            checks = json.loads(r.reversal_checks) if isinstance(r.reversal_checks, str) else (r.reversal_checks or {})
        except Exception:
            checks = {}
        grade, score = reversal_grade(checks)
        price = float(r.close) if r.close is not None else None
        chg = r.price_change_pct
        out.append({
            'ticker': str(r.ticker), 'date': d, 'price': price,
            'day_pct': round(float(chg), 2) if chg is not None and pd.notna(chg) else None,
            'grade': grade, 'grade_score': score, 'fresh': bool(r.is_fresh_reversal),
            'rsi': checks.get('rsi'), 'rvol': checks.get('rvol'), 'room_pct': checks.get('room_pct'),
            'dist50': checks.get('dist50'), 'ret5': checks.get('ret5'),
            'deep_value': bool(checks.get('deep_value')), 'room_life': checks.get('room_life'),
        })
    out.sort(key=lambda z: (-z['grade_score'], z['ticker']))
    return out


def build_reversal_email(items: list, ctx: dict) -> tuple:
    """(subject, html, text) for the immediate reversal alert."""
    now = ctx.get('now') or datetime.now(BD_TZ)
    clock = now.strftime('%I:%M %p').lstrip('0')
    final = bool(ctx.get('is_final'))
    app_url = os.environ.get('APP_URL', 'https://dse-sniper.maksudul.com').rstrip('/')
    season = ctx.get('season') or {}
    light = ctx.get('light')
    if len(items) == 1:
        it = items[0]
        subject = f"🚨 REVERSAL SIGNAL — {it['ticker']} @ {it['price']} Tk (Grade {it['grade']})"
    else:
        subject = (f"🚨 {len(items)} REVERSAL SIGNALS — "
                   + _name_list([f"{i['ticker']} ({i['grade']})" for i in items], 6))
    when = "confirmed at the close" if final else f"live at {clock}"

    def fnum(v, fmt):
        return fmt.format(v) if isinstance(v, (int, float)) else '—'

    rows, t = [], [f"REVERSAL SIGNAL ({when})", '']
    for it in items:
        px = it['price'] or 0
        stop, target = round(px * 0.90, 1), round(px * 1.25, 1)
        gcol = {'A': '#059669', 'B': '#65a30d', 'C': '#ca8a04', 'D': '#ea580c'}[it['grade']]
        facts = [f"RSI {fnum(it['rsi'], '{:.0f}')}", f"volume {fnum(it['rvol'], '{:.1f}')}x normal",
                 f"{fnum(it['room_pct'], '{:.0f}')}% vs its 120-day high",
                 f"{fnum(it['ret5'], '{:+.0f}')}% in 5 days"]
        if it['deep_value']:
            facts.append("deep value (near its 1-year low)")
        day_pct = it.get('day_pct')
        rows.append(f"""
<tr><td style="padding:12px;border-bottom:1px solid #e5e7eb">
  <div style="font-size:18px;font-weight:800;color:#111827">{_html.escape(it['ticker'])}
    <span style="font-weight:400;color:#6b7280;font-size:14px">{px} Tk{f" ({day_pct:+.1f}% today)" if day_pct is not None else ''}</span>
    <span style="background:{gcol};color:#fff;font-size:12px;padding:2px 8px;border-radius:4px;margin-left:6px">Grade {it['grade']}</span>
    {"<span style='background:#dcfce7;color:#166534;font-size:10px;padding:1px 5px;border-radius:3px;margin-left:4px'>FIRST DAY</span>" if it['fresh'] else ''}
  </div>
  <div style="font-size:13px;color:#374151;margin-top:3px">{_html.escape(' · '.join(facts))}</div>
  <div style="font-size:12px;color:#6b7280;margin-top:3px">Playbook exit: stop <b>{stop}</b> (−10%) · target <b>{target}</b> (+25%) · or sell after 20 sessions</div>
</td></tr>""")
        t.append(f"{it['ticker']}  {px} Tk  Grade {it['grade']}  " + ', '.join(facts))
        t.append(f"   stop {stop} (-10%) / target {target} (+25%) / 20 sessions")

    notes = []
    if not final:
        notes.append("This is a LIVE signal. It only counts if the stock is still green at the close — "
                     f"the closing call (~{market_clock.call_text()}) will say which are still on.")
    b = season.get('breadth_pct')
    if b is not None:
        notes.append(f"Market breadth is {b:.0f}%. " + (
            "Reversal season — this signal has paid best when breadth is under 45%."
            if b < 45 else
            "Careful: the reversal edge was about zero when breadth is this high (45%+). Buy small or skip."))
    if light:
        notes.append(f"Buy Radar light: {light}.")
    notes_html = ''.join(f"<li>{_html.escape(n)}</li>" for n in notes)

    html = f"""<div style="font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;max-width:580px;margin:0 auto;color:#111827">
<div style="background:#7c3aed;color:#fff;padding:14px 16px;border-radius:8px 8px 0 0">
  <div style="font-size:12px;opacity:.9">DSE Sniper · {_html.escape(when)}</div>
  <div style="font-size:20px;font-weight:800;margin-top:2px">🚨 REVERSAL SIGNAL{'S' if len(items) > 1 else ''} — {len(items)} stock{'s' if len(items) > 1 else ''}</div>
</div>
<div style="border:1px solid #e5e7eb;border-top:0;border-radius:0 0 8px 8px;padding:14px 16px">
  <p style="margin:0;font-size:14px">Deeply oversold, and today is the <b>first green day on real volume</b> — the bottom-turn setup.</p>
  <table style="width:100%;border-collapse:collapse;border:1px solid #e5e7eb;margin-top:10px">{''.join(rows)}</table>
  <ul style="margin:12px 0 0;padding-left:18px;font-size:13px;color:#374151;line-height:1.5">{notes_html}</ul>
  <p style="margin:16px 0 0"><a href="{app_url}/" style="background:#111827;color:#fff;text-decoration:none;padding:8px 14px;border-radius:6px;font-size:13px">Open the Reversals list</a></p>
  <p style="margin:12px 0 0;font-size:11px;color:#9ca3af">Not financial advice. Grade A reversals won most often in the app's own study; any single trade can lose.</p>
</div></div>"""
    t += [''] + [f"- {n}" for n in notes] + ['', f"{app_url}/"]
    return subject, html, '\n'.join(t)


def process_reversals(engine, as_of: str | None, is_final: bool = False, now: datetime | None = None,
                      light: str | None = None, season_fn=None, dry_run: bool = False) -> dict:
    """Email any reversal signal that has fired today and not been emailed yet.
    Immediate: no second-scan confirmation and no spacing between emails."""
    now = now or datetime.now(BD_TZ)
    today = now.strftime('%Y-%m-%d')
    if as_of != today:
        return {'action': 'skip', 'why': f"latest data is {as_of}, not today"}
    ensure_tables(engine)
    firing = current_reversals(engine, day=today)
    st = _load_state(engine, today)
    st['rev_now'] = [f['ticker'] for f in firing]
    new = [f for f in firing if f['ticker'] not in st['reversals']]
    out = {'action': 'none', 'firing': st['rev_now']}
    if new and not dry_run:
        season = None
        if season_fn is not None:
            try:
                season = season_fn()
            except Exception as e:
                logger.debug(f"season lookup failed: {e}")
        subject, html, text_body = build_reversal_email(
            new, {'now': now, 'is_final': is_final, 'season': season, 'light': light})
        if email_configured():
            ok, err = send_email(subject, html, text_body)
        else:
            ok, err = False, 'email not configured'
        _log_alert(engine, today, 'reversal', light, [f['ticker'] for f in new], subject, ok, err)
        out = {'action': 'reversal', 'ok': ok, 'error': err, 'subject': subject,
               'new': [f['ticker'] for f in new]}
        if ok:
            logger.info(f"reversal email sent: {subject}")
            stamp = now.strftime('%H:%M')
            for f in new:
                st['reversals'][f['ticker']] = {'at': stamp, 'price': f['price']}
        else:
            logger.error(f"reversal email FAILED: {err}")
    elif new:
        out = {'action': 'reversal (dry run)', 'new': [f['ticker'] for f in new]}
    if not dry_run:
        _save_state(engine, today, st)
    return out


# ------------------------------------------------------------------------- #
# Decide what (if anything) this scan is worth
# ------------------------------------------------------------------------- #
def process_scan(engine, result: dict, is_final: bool = False, now: datetime | None = None,
                 dry_run: bool = False) -> dict:
    """Called after every scheduled scrape. Sends at most one email."""
    now = now or datetime.now(BD_TZ)
    today = now.strftime('%Y-%m-%d')
    if result.get('error') or not result.get('light'):
        return {'action': 'skip', 'why': 'no radar result'}
    if result.get('as_of') != today:
        return {'action': 'skip', 'why': f"latest data is {result.get('as_of')}, not today"}
    ensure_tables(engine)
    st = _load_state(engine, today)
    minute = now.hour * 60 + now.minute
    light = result['light']['state']
    picks = result.get('picks') or []
    names = [p['ticker'] for p in picks]
    bar = float((result.get('rules') or {}).get('buy_min_score', 90.0))
    solid = {p['ticker'] for p in picks if p['score'] >= bar + NEW_MARGIN}

    # Consecutive-scan counters (the two-scans-in-a-row confirmation).
    st['streak'] = {t: st['streak'].get(t, 0) + 1 for t in names}
    st['light_streak'] = st['light_streak'] + 1 if st['light'] == light else 1
    prev_light_emailed = st['light_emailed']
    st['light'] = light
    emailed = set(st['emailed'])
    kind, ctx = None, {'now': now}

    if is_final:
        if not dry_run:
            log_picks(engine, result)
        fresh = [t for t in names if t not in emailed]
        if light == 'GREEN' and fresh and st['kinds'] and 'afterclose' not in st['kinds']:
            kind, ctx['new'] = 'afterclose', fresh
    elif minute >= market_clock.closing_call_min(now):
        if 'closing' not in st['kinds']:
            kind = 'closing'
            ctx['rev_on'] = [t for t in st['reversals'] if t in st['rev_now']]
            ctx['rev_faded'] = [t for t in st['reversals'] if t not in st['rev_now']]
            ctx['new'] = [t for t in names if t not in emailed] if st['kinds'] else []
            ctx['kept'] = [t for t in names if t in emailed]
            ctx['dropped'] = [t for t in st['emailed'] if t not in names]
    elif minute >= MORNING_MIN:
        gap_ok = st['last_sent_min'] is None or minute - st['last_sent_min'] >= MIN_GAP_MIN
        if 'morning' not in st['kinds']:
            kind = 'morning'
        elif (prev_light_emailed and light != prev_light_emailed
              and st['light_streak'] >= CONFIRM_SCANS and gap_ok):
            kind, ctx['prev_light'] = 'light', prev_light_emailed
        elif light == 'GREEN' and gap_ok:
            fresh = [t for t in names if t not in emailed and t in solid
                     and st['streak'].get(t, 0) >= CONFIRM_SCANS]
            if fresh:
                kind, ctx['new'] = 'update', fresh

    out = {'action': kind or 'none', 'light': light, 'buy_grade': len(names)}
    if kind and not dry_run:
        if email_configured():
            out.update(send_brief(engine, result, kind, ctx))
        else:
            out.update({'ok': False, 'error': 'email not configured'})
            logger.warning("radar: email not configured (RESEND_API_KEY / RADAR_EMAIL_TO)")
        if out.get('ok'):
            st['kinds'].append(kind)
            st['last_sent_min'] = minute
            st['light_emailed'] = light
            # Names the owner has now been shown: never "new" again today.
            st['emailed'] = sorted(emailed | set(names))
    if not dry_run:
        _save_state(engine, today, st)
    return out
