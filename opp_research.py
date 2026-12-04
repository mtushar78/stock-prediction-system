"""Shared research plumbing for the unified Buy Radar study.

  * load_history()     — every ticker's daily bars from the local SQLite
  * build_panel()      — point-in-time feature panel (src/opp_features.py) +
                         realistic forward trade outcomes for EVERY liquid
                         (ticker, day) since 2014
  * simulate_trades()  — the trade the user can actually make on DSE

Trade model (what "a signal worked" means everywhere in this study):
  signal at the close of day t  ->  buy during day t+1 at that day's typical
  price (H+L+C)/3  ->  shares mature T+2, so the first possible sale is day t+3
  ->  exit at +TARGET, at -STOP (stop checked first if both hit the same day),
  or at the close after HORIZON sessions  ->  minus 1.0% round-trip cost.
  A stock locked at the upper circuit on the buy day is counted as NOT FILLED.

PRIMARY rule = hold 30 sessions with a -15% disaster stop and NO profit target.
Measured on the model's picks (2018-2026, out-of-sample): tight stops (-7%),
profit targets (+10%) and "sell below the 20-day average" exits each DESTROY
1-3 points per trade — DSE winners are few and large, so the edge is in
letting them run.

Used by audit_three_scanners.py and train_opportunity_model.py.
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

from src.opp_features import (FEATURES, add_context, adjust_ohlc, clean_ohlc,  # noqa: E402
                              ticker_features)

DB_PATH = ROOT / 'data' / 'dse_history.db'
OUT_DIR = ROOT / 'outputs' / 'research'
PANEL_PATH = OUT_DIR / 'opp_panel.pkl'

COST = 0.010            # round trip: 0.8% measured commission + 0.2% slippage
T2_BARS = 2             # bought on day d0 -> first sale on d0+2
MIN_BARS = 260
PANEL_START = '2014-01-01'

# (name, target, stop, horizon bars)
TRADE_RULES = [
    ('t10s7h20', 0.10, 0.07, 20),
    ('t8s6h10', 0.08, 0.06, 10),
    ('t15s8h30', 0.15, 0.08, 30),
    ('t10s12h20', 0.10, 0.12, 20),      # same target, wide "disaster" stop
    ('t12s99h20', 0.12, 0.99, 20),      # target + time exit, no stop
    ('t8s10h10', 0.08, 0.10, 10),
    # Patience exits (no profit target — DSE winners have a fat right tail):
    ('hold20s15', 9.99, 0.15, 20),
    ('hold30s15', 9.99, 0.15, 30),
    ('hold40s15', 9.99, 0.15, 40),
]
PRIMARY = 'hold30s15'       # the exit the study recommends (see docs/BUY_RADAR.md)
# Same rules but buying at the CLOSE of the signal day (the 1:35 PM "closing
# call") instead of during the next session.
CLOSE_ENTRY_RULES = ('t10s7h20', 't10s12h20', 'hold30s15')


def load_history(start: str | None = None) -> dict:
    """{ticker: DataFrame(date, open, high, low, close, volume)} — close > 0 only."""
    con = sqlite3.connect(str(DB_PATH))
    q = "SELECT ticker, date, open, high, low, close, volume FROM stock_data WHERE close > 0"
    if start:
        q += f" AND date >= '{start}'"
    q += " ORDER BY ticker, date"
    df = pd.read_sql_query(q, con)
    con.close()
    for col in ('open', 'high', 'low', 'close', 'volume'):
        df[col] = pd.to_numeric(df[col], errors='coerce')
    df = df.dropna(subset=['close'])
    df['volume'] = df['volume'].fillna(0.0)
    df['date'] = df['date'].astype(str).str[:10]
    return {str(tk): g.reset_index(drop=True) for tk, g in df.groupby('ticker', sort=True)}


def load_sectors() -> dict:
    con = sqlite3.connect(str(DB_PATH))
    try:
        s = pd.read_sql_query("SELECT ticker, sector FROM fundamentals WHERE sector IS NOT NULL", con)
    finally:
        con.close()
    return dict(zip(s['ticker'].astype(str), s['sector'].astype(str)))


def simulate_trades(h, l, c, v, target, stop, horizon, cost=COST, at_close=False):
    """Net return of the trade signalled at each bar t (NaN = unknown / not filled).

    Returns (net, exit_bars). See the module docstring for the trade model.
    """
    n = len(c)
    net = np.full(n, np.nan)
    held = np.full(n, np.nan)
    eo = 0 if at_close else 1            # entry bar = signal bar + eo
    nt = n - horizon - eo                # signal bars with a complete future
    if nt <= 1:
        return net, held
    he, le, ce, ve = h[eo:nt + eo], l[eo:nt + eo], c[eo:nt + eo], v[eo:nt + eo]
    E = ce.copy() if at_close else (he + le + ce) / 3.0
    pc = np.concatenate(([np.nan], c[:nt - 1])) if at_close else c[0:nt]
    with np.errstate(divide='ignore', invalid='ignore'):
        if at_close:      # closed pinned at the upper circuit: nothing on offer
            locked = (ce / pc - 1.0 >= 0.09) & (ce >= he * 0.999)
        else:             # one-price bar at the limit: unbuyable all day
            locked = (he == le) & (ce / pc - 1.0 >= 0.085)
    alive = ~(locked | (ve <= 0)) & (E > 0)
    filled = alive.copy()
    ex = np.full(nt, np.nan)
    hb = np.full(nt, np.nan)
    stop_px = E * (1.0 - stop)
    tgt_px = E * (1.0 + target)
    for k in range(T2_BARS, horizon + 1):
        hk = h[eo + k: nt + eo + k]
        lk = l[eo + k: nt + eo + k]
        hs = alive & (lk <= stop_px)
        ex[hs] = np.where(hk[hs] < stop_px[hs], (hk[hs] + lk[hs]) / 2.0, stop_px[hs])
        hb[hs] = k
        alive = alive & ~hs
        ht = alive & (hk >= tgt_px)
        ex[ht] = np.where(lk[ht] > tgt_px[ht], (hk[ht] + lk[ht]) / 2.0, tgt_px[ht])
        hb[ht] = k
        alive = alive & ~ht
    ck = c[eo + horizon: nt + eo + horizon]
    ex[alive] = ck[alive]
    hb[alive] = horizon
    with np.errstate(divide='ignore', invalid='ignore'):
        r = ex / E - 1.0 - cost
    r[~filled] = np.nan
    net[:nt] = r
    held[:nt] = np.where(filled, hb, np.nan)
    return net, held


def _fwd_from_entry(h, l, c, k):
    """Close k bars after the buy day vs the buy-day typical price (gross)."""
    n = len(c)
    out = np.full(n, np.nan)
    nt = n - k - 1
    if nt <= 0:
        return out
    E = (h[1:nt + 1] + l[1:nt + 1] + c[1:nt + 1]) / 3.0
    with np.errstate(divide='ignore', invalid='ignore'):
        out[:nt] = c[1 + k: nt + 1 + k] / E - 1.0
    return out


def ticker_frame(tk: str, g: pd.DataFrame, sector: str | None, with_labels=True) -> pd.DataFrame | None:
    """Feature (+ label) frame for one ticker; None if too little history."""
    if len(g) < MIN_BARS:
        return None
    o, h, l, c = clean_ohlc(g['open'].to_numpy(), g['high'].to_numpy(),
                            g['low'].to_numpy(), g['close'].to_numpy())
    v = g['volume'].to_numpy(dtype=float)
    c_raw = c.copy()
    o, h, l, c, _f, _gaps = adjust_ohlc(o, h, l, c)
    F = ticker_features(o, h, l, c, v, c_raw=c_raw)
    out = pd.DataFrame({k: np.asarray(val, dtype=np.float32) for k, val in F.items()})
    out.insert(0, 'ticker', tk)
    out.insert(1, 'date', g['date'].to_numpy())
    out['sector'] = sector
    out['bar'] = np.arange(len(g), dtype=np.int32)
    if with_labels:
        for name, tgt, stp, hz in TRADE_RULES:
            net, held = simulate_trades(h, l, c, v, tgt, stp, hz)
            out[f'net_{name}'] = net.astype(np.float32)
            out[f'held_{name}'] = held.astype(np.float32)
            if name in CLOSE_ENTRY_RULES:
                cnet, cheld = simulate_trades(h, l, c, v, tgt, stp, hz, at_close=True)
                out[f'cnet_{name}'] = cnet.astype(np.float32)
                out[f'cheld_{name}'] = cheld.astype(np.float32)
        for k in (5, 10, 20, 30, 40):
            out[f'fwd{k}'] = _fwd_from_entry(h, l, c, k).astype(np.float32)
            cf = np.full(len(c), np.nan)
            cf[:len(c) - k] = c[k:] / c[:len(c) - k] - 1.0      # from the signal close
            out[f'cfwd{k}'] = cf.astype(np.float32)
        # 20-bar max favourable / adverse excursion from the entry price
        n = len(c)
        mfe = np.full(n, np.nan)
        mae = np.full(n, np.nan)
        nt = n - 21
        if nt > 0:
            E = (h[1:nt + 1] + l[1:nt + 1] + c[1:nt + 1]) / 3.0
            hw = np.lib.stride_tricks.sliding_window_view(h, 20)
            lw = np.lib.stride_tricks.sliding_window_view(l, 20)
            mfe[:nt] = hw[2:2 + nt].max(axis=1) / E - 1.0
            mae[:nt] = lw[2:2 + nt].min(axis=1) / E - 1.0
        out['mfe20'] = mfe.astype(np.float32)
        out['mae20'] = mae.astype(np.float32)
    return out


def build_panel(save=True, verbose=True) -> pd.DataFrame:
    hist = load_history()
    sectors = load_sectors()
    frames = []
    for tk, g in hist.items():
        fr = ticker_frame(tk, g, sectors.get(tk))
        if fr is not None:
            frames.append(fr)
    df = pd.concat(frames, ignore_index=True)
    del frames
    if verbose:
        print(f"raw feature rows: {len(df):,} from {df['ticker'].nunique()} tickers")
    # Context needs ~65 dates of warm-up before the panel start.
    df = df[df['date'] >= '2013-06-01']
    df = add_context(df)
    df = df[(df['date'] >= PANEL_START) & df['liquid'] & (df['bar'] >= MIN_BARS - 1)]
    df = df.reset_index(drop=True)
    for col in df.columns:
        if df[col].dtype == np.float64:
            df[col] = df[col].astype(np.float32)
    if save:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        df.to_pickle(PANEL_PATH)
    if verbose:
        print(f"panel rows (liquid, {PANEL_START}+): {len(df):,}; "
              f"dates {df['date'].min()} .. {df['date'].max()}")
    return df


def load_panel() -> pd.DataFrame:
    if not PANEL_PATH.exists():
        return build_panel()
    return pd.read_pickle(PANEL_PATH)


def summarize(sub: pd.DataFrame, col: str = f'net_{PRIMARY}') -> dict:
    """Trade stats for a set of signals (NaN = unfilled / no future -> dropped)."""
    r = sub[col].to_numpy(dtype=float)
    r = r[np.isfinite(r)]
    if r.size == 0:
        return {'n': 0}
    wins = r[r > 0]
    losses = r[r <= 0]
    pf = (wins.sum() / -losses.sum()) if losses.size and losses.sum() < 0 else float('inf')
    return {
        'n': int(r.size),
        'win%': round(float((r > 0).mean() * 100), 1),
        'avg%': round(float(r.mean() * 100), 2),
        'med%': round(float(np.median(r) * 100), 2),
        'pf': round(float(pf), 2),
    }


if __name__ == '__main__':
    import time
    t0 = time.time()
    p = build_panel()
    print(f"built in {time.time() - t0:.1f}s; columns: {len(p.columns)}")
    base = summarize(p)
    print("universe baseline (every liquid stock, every day):", base)
    for name, *_ in TRADE_RULES:
        print(name, summarize(p, f'net_{name}'))
    miss = p[FEATURES].isna().mean().sort_values(ascending=False).head(8)
    print("most-missing features:\n", miss.round(3).to_string())
