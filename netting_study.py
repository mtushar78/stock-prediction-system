"""Scrip netting (same-day buy and sell) — what the price history says.

DSE allows buying and selling the same share on the same day from 17 Dec 2026,
at first only for 28 of the DS30 stocks. This study asks one question with the
only history there is (daily open / high / low / close since 2018):

    Can a same-day trade in these stocks pay for its own costs?

Every test buys and sells INSIDE one day and pays 1% for the round trip (0.5%
each side — the same cost every other backtest in this app uses).

  ROOM     how far these stocks move in a day (high vs low).
  PERFECT  the best a day trade could ever do: buy the day's low, sell the
           day's high. Nobody can do this; it is the ceiling.
  DIP      rest a buy order d% below yesterday's close; if it fills, sell at
           the close. Exact on daily bars (filled when low <= the order).
  UP       buy when the price is up u% on the day; sell at the close. Exact on
           daily bars (triggered when high >= the level).
  UP-TOP   the same buy, sold at the day's HIGH — the ceiling for any
           "buy strength, sell with a target" rule (EMA cross, RSI, breakout).

What daily bars cannot test: targets and stops inside the day (the order of the
high and the low is unknown). The robot's tick recorder (day_ticks) fixes that
from now on.

    python netting_study.py            # prints the tables, writes outputs/research/netting_study.json
"""
from __future__ import annotations

import json
import math
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
from src.day_trader import ELIGIBLE, FEE  # noqa: E402

DB = ROOT / 'data' / 'dse_history.db'
OUT = ROOT / 'outputs' / 'research' / 'netting_study.json'
START = '2018-01-01'
# The same company under its old trading code (longer history).
OLD_CODES = {'BSCCL': 'BSCPLC', 'LHBL': 'LHB'}
TICK = 0.1


def load() -> pd.DataFrame:
    names = sorted(set(ELIGIBLE) | set(OLD_CODES))
    con = sqlite3.connect(DB)
    q = ("SELECT date, ticker, open, high, low, close, volume FROM stock_data "
         f"WHERE ticker IN ({','.join('?' * len(names))}) AND date >= '2017-10-01' ORDER BY ticker, date")
    df = pd.read_sql_query(q, con, params=names)
    con.close()
    df['date'] = df['date'].astype(str).str[:10]
    df['ticker'] = df['ticker'].replace(OLD_CODES)
    df = df[df['close'] > 0].drop_duplicates(['ticker', 'date'], keep='last').sort_values(['ticker', 'date'])
    g = df.groupby('ticker', sort=False)
    df['pc'] = g['close'].shift(1)                                  # yesterday's close
    df['ret1'] = df['pc'] / g['close'].shift(2) - 1.0               # yesterday's move
    df['rng'] = (df['high'] - df['low']) / df['pc']
    df['atr20'] = g['rng'].transform(lambda s: s.shift(1).rolling(20, min_periods=10).mean())
    v20 = g['volume'].transform(lambda s: s.shift(1).rolling(20, min_periods=10).mean())
    df['rvol_y'] = g['volume'].shift(1) / v20                       # yesterday's volume vs usual
    df['ma20'] = g['close'].transform(lambda s: s.shift(1).rolling(20, min_periods=10).mean())
    df['up_trend'] = df['pc'] > df['ma20']
    # Equal-weight market of the same stocks, yesterday vs its own 20-day average.
    day_ret = (df['close'] / df['pc'] - 1.0).clip(-0.1, 0.1).groupby(df['date']).mean()
    lvl = (1.0 + day_ret).cumprod()
    mkt_up = (lvl.shift(1) > lvl.shift(1).rolling(20, min_periods=10).mean())
    df['mkt_up'] = df['date'].map(mkt_up).fillna(False).astype(bool)
    df = df[(df['date'] >= START) & df['pc'].notna()]
    # A real trading day with sane prices: inside the daily price limit, high >= low > 0.
    ok = ((df['low'] > 0) & (df['high'] >= df['low'])
          & ((df['close'] / df['pc'] - 1.0).abs() <= 0.11)
          & ((df['high'] / df['pc'] - 1.0) <= 0.11) & ((df['low'] / df['pc'] - 1.0) >= -0.11))
    df = df[ok].copy()
    df['open'] = df['open'].where((df['open'] >= df['low']) & (df['open'] <= df['high']), df['pc'])
    df['open'] = df['open'].clip(df['low'], df['high'])
    return df


def net(entry, exit_):
    """Return after 0.5% on the buy and 0.5% on the sell."""
    return (exit_ * (1.0 - FEE)) / (entry * (1.0 + FEE)) - 1.0


def summary(r: pd.Series, days: int) -> dict:
    r = r.dropna()
    if len(r) == 0:
        return {'n': 0}
    wins, losses = r[r > 0], r[r <= 0]
    return {'n': int(len(r)), 'per_day': round(len(r) / max(days, 1), 2),
            'win': round(float((r > 0).mean()) * 100.0, 0), 'avg': round(float(r.mean()) * 100.0, 2),
            'median': round(float(r.median()) * 100.0, 2),
            'avg_win': round(float(wins.mean()) * 100.0, 2) if len(wins) else None,
            'avg_loss': round(float(losses.mean()) * 100.0, 2) if len(losses) else None}


def dip(df: pd.DataFrame, d: float) -> pd.DataFrame:
    level = np.floor(df['pc'] * (1.0 - d) / TICK + 1e-9) * TICK
    hit = df['low'] <= level + 1e-9
    entry = np.minimum(level, df['open'])                 # a gap below the order fills at the open
    out = df[hit].copy()
    out['entry'] = entry[hit]
    out['r_close'] = net(out['entry'], out['close'])
    out['r_top'] = net(out['entry'], out['high'])
    return out


def up(df: pd.DataFrame, u: float) -> pd.DataFrame:
    level = np.ceil(df['pc'] * (1.0 + u) / TICK - 1e-9) * TICK
    hit = df['high'] >= level - 1e-9
    entry = np.maximum(level, df['open'])                 # a gap above the level buys at the open
    out = df[hit].copy()
    out['entry'] = entry[hit]
    out['r_close'] = net(out['entry'], out['close'])
    out['r_top'] = net(out['entry'], out['high'])
    return out


def fmt(name: str, s: dict) -> str:
    if not s.get('n'):
        return f"  {name:<46} no trades"
    return (f"  {name:<46} n={s['n']:>6}  {s['per_day']:>5}/day  win {s['win']:>3.0f}%  "
            f"avg {s['avg']:+6.2f}%  median {s['median']:+6.2f}%  "
            f"(win {s['avg_win'] if s['avg_win'] is not None else 0:+.2f}% / loss "
            f"{s['avg_loss'] if s['avg_loss'] is not None else 0:+.2f}%)")


def main() -> dict:
    df = load()
    days = df['date'].nunique()
    res: dict = {'period': f"{df['date'].min()} .. {df['date'].max()}", 'days': int(days),
                 'stocks': int(df['ticker'].nunique()), 'rows': int(len(df)), 'round_trip_pct': FEE * 200.0}
    print(f"\nScrip netting study — {res['stocks']} stocks, {res['period']}, {days} market days, "
          f"{len(df):,} stock-days. Costs: {FEE * 200:.1f}% a round trip.\n")

    # ---- ROOM ------------------------------------------------------------- #
    rng = df['rng'] * 100.0
    room = {'median': round(float(rng.median()), 2), 'mean': round(float(rng.mean()), 2),
            'over_2': round(float((rng >= 2).mean()) * 100.0, 0), 'over_3': round(float((rng >= 3).mean()) * 100.0, 0),
            'over_5': round(float((rng >= 5).mean()) * 100.0, 0)}
    res['room'] = room
    print("ROOM — the day's high vs low, as % of yesterday's close")
    print(f"  median {room['median']}%, mean {room['mean']}%.  Days with 2%+: {room['over_2']:.0f}%, "
          f"3%+: {room['over_3']:.0f}%, 5%+: {room['over_5']:.0f}%")
    per = (df.groupby('ticker')['rng'].median() * 100.0).round(2).sort_values(ascending=False)
    last250 = df[df['date'] >= sorted(df['date'].unique())[-250]]
    per250 = (last250.groupby('ticker')['rng'].median() * 100.0).round(2)
    res['room_by_stock'] = {t: {'all': float(per[t]), 'last_year': float(per250.get(t, np.nan))} for t in per.index}
    print("  by stock (median, all years | last 250 days): "
          + ", ".join(f"{t} {per[t]}|{per250.get(t, float('nan'))}" for t in per.index))

    # ---- PERFECT ---------------------------------------------------------- #
    perfect = net(df['low'], df['high'])
    res['perfect'] = summary(perfect, days)
    print("\nPERFECT — buy the exact low, sell the exact high (impossible; the ceiling)")
    print(fmt('every stock, every day', res['perfect']))

    # ---- OPEN -> CLOSE ---------------------------------------------------- #
    real_open = df[(df['open'] - df['pc']).abs() > 1e-9]
    res['open_close'] = summary(net(real_open['open'], real_open['close']), real_open['date'].nunique())
    print("\nOPEN -> CLOSE — buy the open, sell the close (days with a real open price)")
    print(fmt('every stock, every day', res['open_close']))

    # ---- DIP / UP --------------------------------------------------------- #
    res['dip'], res['up'], res['up_top'], res['dip_top'] = {}, {}, {}, {}
    print("\nDIP — buy d% below yesterday's close, sell at the close")
    for d in (0.01, 0.015, 0.02, 0.03, 0.04, 0.05):
        t = dip(df, d)
        key = f"{d * 100:g}"
        res['dip'][key] = summary(t['r_close'], days)
        res['dip_top'][key] = summary(t['r_top'], days)
        print(fmt(f"dip {key}%", res['dip'][key]))
    print("\nUP — buy when it is up u% on the day, sell at the close")
    for u in (0.01, 0.015, 0.02, 0.03, 0.04, 0.05):
        t = up(df, u)
        key = f"{u * 100:g}"
        res['up'][key] = summary(t['r_close'], days)
        res['up_top'][key] = summary(t['r_top'], days)
        print(fmt(f"up {key}%", res['up'][key]))
    print("\nUP-TOP — the same buys, sold at the day's exact HIGH (the ceiling for buy-strength rules)")
    for key, s in res['up_top'].items():
        print(fmt(f"up {key}% -> day high", s))
    print("\nDIP-TOP — the dip buys, sold at the day's exact HIGH (ceiling; the high may come BEFORE the dip)")
    for key, s in res['dip_top'].items():
        print(fmt(f"dip {key}% -> day high", s))

    # ---- filters known BEFORE the day starts ------------------------------- #
    print("\nFILTERS known before the open (on 'up 2%' and 'dip 3%', sold at the close)")
    res['filters'] = {}
    cuts = {
        'all': lambda t: t,
        'market above its 20-day average': lambda t: t[t['mkt_up']],
        'market below its 20-day average': lambda t: t[~t['mkt_up']],
        'stock above its 20-day average': lambda t: t[t['up_trend']],
        'stock below its 20-day average': lambda t: t[~t['up_trend']],
        'busy yesterday (volume 2x usual)': lambda t: t[t['rvol_y'] >= 2],
        'jumpy stock (usual day range 3%+)': lambda t: t[t['atr20'] >= 0.03],
        'calm stock (usual day range under 2%)': lambda t: t[t['atr20'] < 0.02],
        'rose 2%+ yesterday': lambda t: t[t['ret1'] >= 0.02],
        'fell 2%+ yesterday': lambda t: t[t['ret1'] <= -0.02],
        'last 250 market days only': lambda t: t[t['date'] >= sorted(df['date'].unique())[-250]],
    }
    for label, base in (('up 2%', up(df, 0.02)), ('dip 3%', dip(df, 0.03))):
        res['filters'][label] = {}
        for name, f in cuts.items():
            s = summary(f(base)['r_close'], days)
            res['filters'][label][name] = s
            print(fmt(f"{label} · {name}", s))

    # ---- by year, to see whether anything is stable ------------------------ #
    print("\nBY YEAR ('up 2%' -> close | 'dip 3%' -> close): avg % after costs (trades)")
    res['by_year'] = {}
    a, b = up(df, 0.02), dip(df, 0.03)
    for yr in sorted(df['date'].str[:4].unique()):
        ra, rb = a[a['date'].str[:4] == yr]['r_close'], b[b['date'].str[:4] == yr]['r_close']
        res['by_year'][yr] = {'up2': [round(float(ra.mean()) * 100, 2) if len(ra) else None, int(len(ra))],
                              'dip3': [round(float(rb.mean()) * 100, 2) if len(rb) else None, int(len(rb))]}
        print(f"  {yr}: up2 {res['by_year'][yr]['up2'][0]}% ({len(ra)})   dip3 {res['by_year'][yr]['dip3'][0]}% ({len(rb)})")

    # ---- what a rule must do to break even --------------------------------- #
    c = FEE * 200.0
    res['break_even'] = [{'target': t, 'stop': s, 'win_needed': round((s + c) / (t + s) * 100.0, 0)}
                         for t, s in ((1.5, 1.0), (2.0, 1.0), (2.0, 1.5), (3.0, 1.5), (4.0, 2.0))]
    print("\nBREAK-EVEN — win rate a target/stop rule needs, with 1% costs")
    for x in res['break_even']:
        print(f"  target +{x['target']}% / stop -{x['stop']}%  ->  must win {x['win_needed']:.0f}% of trades")

    OUT.parent.mkdir(parents=True, exist_ok=True)

    def clean(o):
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items()}
        if isinstance(o, list):
            return [clean(v) for v in o]
        if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
            return None
        return o
    OUT.write_text(json.dumps(clean(res), indent=1))
    print(f"\nsaved {OUT}")
    return res


if __name__ == '__main__':
    main()
