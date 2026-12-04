"""Shared feature library for the unified Buy Radar (src/opportunity_engine.py).

ONE definition of every feature, used by BOTH the point-in-time research panel
(train_opportunity_model.py) and the live scan — so what the model was trained
on is, by construction, exactly what it sees in production.

Everything here is point-in-time: the value at bar i uses bars <= i only.
Pure numpy/pandas, no DB access.

Concept coverage (the three old menus, as numbers instead of three pages):
  * Coil      — range20 / contraction / ma_cluster / d_sma20 / vol_ratio / dry3
  * Rebound   — dd252 / fall_depth / offlow252 / offlow20 / bars_since_lo* / rsi
  * Momentum  — stack / sl_sma200 / d_sma420 / brk20 / brk60 / rvol / ret60
  * DSE-specific — circuit-limit days, sector money-flow share, breadth regime,
                   cross-sectional strength ranks, Sun-Thu weekday
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

# ---- corporate-action adjustment ---------------------------------------- #
# DSE's circuit breaker caps a normal day at about +/-10%. A close-to-close drop
# beyond 12% where the WHOLE bar sits below the old price (high <= 95% of the
# previous close) is an ex-bonus/rights date, not selling. A drop where the bar
# still traded near the old price is a real crash on a no-limit day — that one
# must stay in the data (the older scanners erased both kinds).
ADJ_DROP = 0.88
ADJ_HIGH_MAX = 0.95
ADJ_JUMP = 1.5          # > +50% in a day = reverse split / data error

CIRCUIT_PCT = 0.09      # a close-to-close move this big = circuit-limit day


def clean_ohlc(o, h, l, c):
    """Repair DSE's zero/garbage bars: low/high/open <= 0 -> close; keep H >= L."""
    c = np.asarray(c, dtype=float)
    o = np.asarray(o, dtype=float).copy()
    h = np.asarray(h, dtype=float).copy()
    l = np.asarray(l, dtype=float).copy()
    h = np.where((h <= 0) | np.isnan(h), c, h)
    l = np.where((l <= 0) | np.isnan(l), c, l)
    o = np.where((o <= 0) | np.isnan(o), c, o)
    h = np.maximum(h, c)
    l = np.minimum(l, c)
    o = np.clip(o, l, h)
    return o, h, l, c


def adjust_ohlc(o, h, l, c):
    """Back-adjust for corporate actions. Returns (o, h, l, c, factor, gap_idx).

    The latest bar's factor is always 1.0, so the last adjusted close is the
    real traded price.
    """
    n = len(c)
    f = np.ones(n)
    if n < 2:
        return o, h, l, c, f, np.array([], dtype=int)
    prev = c[:-1]
    ratio = np.where(prev > 0, c[1:] / np.where(prev > 0, prev, 1.0), 1.0)
    gap_dn = (ratio < ADJ_DROP) & (h[1:] <= prev * ADJ_HIGH_MAX)
    gap_up = ratio > ADJ_JUMP
    is_gap = gap_dn | gap_up
    r = np.where(is_gap, ratio, 1.0)
    f[:-1] = np.cumprod(r[::-1])[::-1]
    return o * f, h * f, l * f, c * f, f, np.flatnonzero(is_gap) + 1


# ---- rolling helpers ---------------------------------------------------- #
def _s(x):
    return pd.Series(x, copy=False)


def _mean(x, w, mp=None):
    return _s(x).rolling(w, min_periods=mp or w).mean().to_numpy()


def _max(x, w, mp=None):
    return _s(x).rolling(w, min_periods=mp or w).max().to_numpy()


def _min(x, w, mp=None):
    return _s(x).rolling(w, min_periods=mp or w).min().to_numpy()


def _std(x, w, mp=None):
    """Rolling sample std, computed window by window.

    Not pandas' rolling().std(): that keeps a running sum whose rounding error
    depends on how much history came before, so the same bar could get a
    different value in training (full history) and live (last ~600 bars).
    """
    x = np.asarray(x, dtype=float)
    out = np.full(len(x), np.nan)
    if len(x) >= w:
        out[w - 1:] = np.lib.stride_tricks.sliding_window_view(x, w).std(axis=1, ddof=1)
    return out


def _sum(x, w, mp=None):
    return _s(x).rolling(w, min_periods=mp or w).sum().to_numpy()


def _shift(x, k):
    out = np.full(len(x), np.nan)
    if k < len(x):
        out[k:] = x[:-k] if k > 0 else x
    return out


def _div(a, b):
    with np.errstate(divide='ignore', invalid='ignore'):
        out = a / b
    out[~np.isfinite(out)] = np.nan
    return out


def _bars_since_extreme(x, w, kind):
    """Bars since the max/min of x over the trailing window w (0 = today)."""
    n = len(x)
    out = np.full(n, np.nan)
    if n < w:
        return out
    win = sliding_window_view(x, w)
    # Last occurrence of the extreme = most recent, so search the reversed window.
    rev = win[:, ::-1]
    pos = rev.argmax(axis=1) if kind == 'max' else rev.argmin(axis=1)
    out[w - 1:] = pos
    return out


def _streak(flag):
    """Length of the current run of True values ending at each bar."""
    flag = np.asarray(flag, dtype=bool)
    idx = np.arange(len(flag))
    last_false = np.maximum.accumulate(np.where(~flag, idx, -1))
    return (idx - last_false).astype(float) * flag


def _rsi(c, period):
    d = np.diff(c, prepend=c[0])
    gain = np.where(d > 0, d, 0.0)
    loss = np.where(d < 0, -d, 0.0)
    ag = _s(gain).ewm(alpha=1 / period, adjust=False).mean().to_numpy()
    al = _s(loss).ewm(alpha=1 / period, adjust=False).mean().to_numpy()
    with np.errstate(divide='ignore', invalid='ignore'):
        rsi = 100.0 - 100.0 / (1.0 + ag / al)
    rsi = np.where(al == 0, 100.0, rsi)
    rsi[:period] = np.nan
    return rsi


# ---- per-ticker features ------------------------------------------------ #
def ticker_features(o, h, l, c, v, c_raw=None) -> dict:
    """All per-ticker features as arrays aligned to the input bars.

    Inputs are ADJUSTED o/h/l/c (see adjust_ohlc) and volume. `c_raw` is the
    unadjusted close (for traded value in BDT and the price level); defaults to c.
    """
    c = np.asarray(c, dtype=float)
    v = np.asarray(v, dtype=float)
    if c_raw is None:
        c_raw = c
    n = len(c)
    F: dict = {}

    pc = _shift(c, 1)
    ret1 = _div(c, pc) - 1.0
    F['ret1'] = ret1
    for k in (2, 5, 10, 20, 60, 120):
        F[f'ret{k}'] = _div(c, _shift(c, k)) - 1.0

    sma10 = _mean(c, 10)
    sma20 = _mean(c, 20)
    sma50 = _mean(c, 50)
    sma200 = _mean(c, 200)
    sma420 = _mean(c, 420)
    F['d_sma20'] = _div(c, sma20) - 1.0
    F['d_sma50'] = _div(c, sma50) - 1.0
    F['d_sma200'] = _div(c, sma200) - 1.0
    F['d_sma420'] = _div(c, sma420) - 1.0
    F['sl_sma20'] = _div(sma20, _shift(sma20, 10)) - 1.0
    F['sl_sma50'] = _div(sma50, _shift(sma50, 10)) - 1.0
    F['sl_sma200'] = _div(sma200, _shift(sma200, 20)) - 1.0
    with np.errstate(invalid='ignore'):
        F['stack'] = ((c > sma10).astype(float) + (sma10 > sma20) + (sma20 > sma50)
                      + (sma50 > sma200))
        F['above50'] = (c > sma50).astype(float)
        F['above20'] = (c > sma20).astype(float)
        F['above200'] = (c > sma200).astype(float)

    hi20, lo20 = _max(h, 20), _min(l, 20)
    hi60, lo60 = _max(h, 60), _min(l, 60)
    hi252, lo252 = _max(h, 252, 120), _min(l, 252, 120)
    chi252, clo252 = _max(c, 252, 120), _min(c, 252, 120)
    F['pos20'] = _div(c - lo20, hi20 - lo20)
    F['pos60'] = _div(c - lo60, hi60 - lo60)
    F['pos252'] = _div(c - clo252, chi252 - clo252)
    F['dd252'] = _div(c, hi252) - 1.0
    F['offlow252'] = _div(c, lo252) - 1.0
    F['offlow20'] = _div(c, lo20) - 1.0
    F['brk20'] = _div(c, _shift(hi20, 1)) - 1.0
    F['brk60'] = _div(c, _shift(hi60, 1)) - 1.0
    F['range20'] = _div(hi20 - lo20, c)
    F['range60'] = _div(hi60 - lo60, c)
    F['contraction'] = _div(F['range20'], F['range60'])

    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    tr[0] = h[0] - l[0]
    F['atr_pct'] = _div(_mean(tr, 14), c)
    vol20 = _std(ret1, 20)
    vol60 = _std(ret1, 60)
    F['vol20'] = vol20
    F['vol_ratio'] = _div(vol20, vol60)
    mx = np.maximum(np.maximum(sma10, sma20), sma50)
    mn = np.minimum(np.minimum(sma10, sma20), sma50)
    F['ma_cluster'] = _div(mx - mn, c)
    F['zs20'] = _div(c - sma20, _std(c, 20))

    av20 = _mean(v, 20)
    av60 = _mean(v, 60)
    av20p = _shift(av20, 1)                 # prior 20 bars, excluding today
    F['rvol'] = _div(v, av20p)
    F['rvol5'] = _div(_mean(v, 5), _shift(av60, 1))
    F['vtrend'] = _div(av20, av60)
    turn = c_raw * v
    F['turn'] = turn
    F['turn20'] = _mean(turn, 20)
    with np.errstate(invalid='ignore'):
        upv = v * (ret1 > 0)
    F['upvol20'] = _div(_sum(upv, 20), _sum(v, 20))
    F['dry3'] = _div(_min(v, 3), av20p)

    with np.errstate(invalid='ignore'):
        rng = h - l
        F['clv'] = np.where(rng > 0, (c - l) / np.where(rng > 0, rng, 1.0), 0.5)
        up = ret1 > 0
        dn = ret1 < 0
        F['up_streak'] = _streak(up)
        F['dn_streak'] = _streak(dn)
        lim_up = (ret1 >= CIRCUIT_PCT).astype(float)
        lim_dn = (ret1 <= -CIRCUIT_PCT).astype(float)
    # Lottery / pump signature: the biggest single-day jump of the last month.
    F['max_ret20'] = _max(np.nan_to_num(ret1, nan=0.0), 20)
    # Closes near the day's high for a week = steady accumulation.
    F['clv5'] = _mean(F['clv'], 5)
    # Amihud illiquidity: how far 1 crore BDT of trading moves the price.
    with np.errstate(divide='ignore', invalid='ignore'):
        imp = np.where(turn > 0, np.abs(ret1) / (turn / 1e7), np.nan)
    F['illiq20'] = np.log10(_s(imp).rolling(20, min_periods=10).mean().to_numpy() + 1e-6)
    F['lim_up10'] = _sum(lim_up, 10)
    F['lim_dn10'] = _sum(lim_dn, 10)
    F['rsi14'] = _rsi(c, 14)
    F['rsi3'] = _rsi(c, 3)

    bs_hi252 = _bars_since_extreme(h, 252, 'max')
    bs_lo252 = _bars_since_extreme(l, 252, 'min')
    F['bs_hi252'] = bs_hi252
    F['bs_lo252'] = bs_lo252
    F['bs_lo20'] = _bars_since_extreme(l, 20, 'min')
    F['bs_hi20'] = _bars_since_extreme(h, 20, 'max')
    # Fallen-angel depth: how far the 1-yr low sits below the 1-yr high, counted
    # only when the low came AFTER the high (a fall, not a rally off an old low).
    with np.errstate(invalid='ignore'):
        fell = bs_lo252 < bs_hi252
    F['fall_depth'] = np.where(fell, _div(lo252, hi252) - 1.0, 0.0)
    F['fall_depth'][np.isnan(bs_hi252)] = np.nan

    F['log_price'] = np.log10(np.where(c_raw > 0, c_raw, np.nan))
    F['close'] = c
    F['close_raw'] = c_raw
    F['volume'] = v
    F['sma20'] = sma20
    F['sma50'] = sma50
    F['sma200'] = sma200
    F['hi20_prev'] = _shift(hi20, 1)
    F['lo20'] = lo20
    F['hi252'] = hi252
    F['lo252'] = lo252
    F['atr'] = _mean(tr, 14)
    return F


# ---- cross-sectional / market / sector context --------------------------- #
LIQ_TURN20 = 500_000.0      # BDT/day — the same liquidity floor the old scanners used
MIN_PRICE = 5.0
MIN_SECTOR_NAMES = 4


def add_context(df: pd.DataFrame) -> pd.DataFrame:
    """Add market-regime, sector-rotation and cross-sectional rank features.

    `df` is long: one row per (date, ticker) with the ticker_features columns
    plus `sector`. Aggregates use the LIQUID universe of each day only. Rolling
    context (breadth change, sector money-flow) needs ~65 dates of history.
    """
    df = df.sort_values(['date', 'ticker']).reset_index(drop=True)
    liq = ((df['turn20'] >= LIQ_TURN20) & (df['close_raw'] >= MIN_PRICE)
           & df['sma50'].notna())
    df['liquid'] = liq.to_numpy()
    L = df[df['liquid']]

    g = L.groupby('date', sort=True)
    mkt = pd.DataFrame({
        'breadth50': g['above50'].mean() * 100.0,
        'breadth20': g['above20'].mean() * 100.0,
        'breadth200': g['above200'].mean() * 100.0,
        'adv': g['ret1'].apply(lambda s: float((s > 0).mean())),
        'mret1': g['ret1'].median(),
        'mret5': g['ret5'].median(),
        'mret20': g['ret20'].median(),
        'mret60': g['ret60'].median(),
        'mturn': g['turn'].sum(),
        'nliq': g['ticker'].size(),
    })
    # Equal-weight market index (mean daily move of the liquid names) vs its own
    # 50-day average: the slow trend half of the market light.
    mkt['ew_ret'] = g['ret1'].mean().clip(-0.10, 0.10).fillna(0.0)
    idx = (1.0 + mkt['ew_ret']).cumprod()
    mkt['idx_d50'] = idx / idx.rolling(50, min_periods=50).mean() - 1.0
    mkt['breadth_chg10'] = mkt['breadth50'] - mkt['breadth50'].shift(10)
    mkt['breadth_chg3'] = mkt['breadth50'] - mkt['breadth50'].shift(3)
    mkt['mturn_ratio'] = mkt['mturn'] / mkt['mturn'].rolling(20, min_periods=10).mean().shift(1)
    mkt['adv5'] = mkt['adv'].rolling(5, min_periods=3).mean()
    mkt['mkt_vol20'] = mkt['mret1'].rolling(20, min_periods=10).std()
    df = df.merge(mkt.drop(columns=['mret1', 'nliq', 'ew_ret']).reset_index(), on='date', how='left')

    # Sector rotation: relative strength + share of market turnover (money flow).
    S = L[L['sector'].notna()]
    sg = S.groupby(['date', 'sector'], sort=True)
    sec = pd.DataFrame({
        'sret5': sg['ret5'].median(),
        'sret20': sg['ret20'].median(),
        'sec_breadth': sg['above50'].mean() * 100.0,
        'sturn': sg['turn'].sum(),
        'sn': sg['ticker'].size(),
    }).reset_index()
    sec = sec.merge(mkt[['mturn', 'mret5', 'mret20', 'breadth50']].reset_index(), on='date', how='left')
    sec['share'] = sec['sturn'] / sec['mturn']
    sec = sec.sort_values(['sector', 'date'])
    sgrp = sec.groupby('sector', sort=False)['share']
    sh5 = sgrp.transform(lambda s: s.rolling(5, min_periods=3).mean())
    sh60 = sgrp.transform(lambda s: s.rolling(60, min_periods=30).mean())
    sec['sec_flow'] = sh5 / sh60
    sec['sec_rs5'] = sec['sret5'] - sec['mret5']
    sec['sec_rs20'] = sec['sret20'] - sec['mret20']
    sec['sec_breadth_rel'] = sec['sec_breadth'] - sec['breadth50']
    thin = sec['sn'] < MIN_SECTOR_NAMES
    for col in ('sec_flow', 'sec_rs5', 'sec_rs20', 'sec_breadth_rel'):
        sec.loc[thin, col] = np.nan
    df = df.merge(sec[['date', 'sector', 'sec_flow', 'sec_rs5', 'sec_rs20', 'sec_breadth_rel']],
                  on=['date', 'sector'], how='left')

    # Cross-sectional strength ranks (0..1) among the day's liquid names.
    for src, dst in (('ret5', 'rk_ret5'), ('ret20', 'rk_ret20'), ('ret60', 'rk_ret60'),
                     ('rvol', 'rk_rvol'), ('turn20', 'rk_turn'), ('range20', 'rk_range20')):
        r = df[src].where(df['liquid'])
        df[dst] = r.groupby(df['date']).rank(pct=True)
    df['rs20'] = df['ret20'] - df['mret20']
    df['rs60'] = df['ret60'] - df['mret60']

    # DSE trades Sunday-Thursday: 0=Sun ... 4=Thu.
    dow = pd.to_datetime(df['date']).dt.dayofweek          # Mon=0..Sun=6
    df['dow'] = ((dow + 1) % 7).astype(float)
    return df


# ---- the market light ----------------------------------------------------- #
# Validated on EVERY liquid stock 2014-2026 (30-session hold, net of 1% costs):
#   GREEN  +0.8% per trade   AMBER  -0.9%   RED  -2.4%
# and on the model's top-5 picks 2018-2026 (out-of-sample):
#   GREEN  +3.9% (51% win)   AMBER   0.0%   RED  -1.3%
WASHOUT_BREADTH = 20.0


def market_light(breadth20, breadth50, breadth_chg10, idx_d50):
    """GREEN / AMBER / RED for one day (scalars) or many (arrays).

    RED   — breadth is deteriorating: fewer stocks above their 20-day average
            than above their 50-day, AND breadth is lower than 10 sessions ago.
    GREEN — breadth is holding or improving AND the market is either in an
            up-trend (equal-weight index above its 50-day average) or fully
            washed out (under 20% of stocks above their 50-day average).
    AMBER — breadth is holding but the market is still below its 50-day
            average and not washed out: the early/middle part of a decline.
    """
    b20 = np.asarray(breadth20, dtype=float)
    b50 = np.asarray(breadth50, dtype=float)
    chg = np.asarray(breadth_chg10, dtype=float)
    idx = np.asarray(idx_d50, dtype=float)
    with np.errstate(invalid='ignore'):
        ok = (b20 > b50) | (chg >= 0)
        strong = (idx > 0) | (b50 < WASHOUT_BREADTH)
    out = np.where(~ok, 'RED', np.where(strong, 'GREEN', 'AMBER'))
    return out.item() if out.ndim == 0 else out


# The model's input columns, in a fixed order (the exported model stores this
# list too and the live scorer follows the stored one).
FEATURES = [
    # trend / stage
    'd_sma20', 'd_sma50', 'd_sma200', 'd_sma420', 'sl_sma20', 'sl_sma50', 'sl_sma200', 'stack',
    # returns
    'ret1', 'ret2', 'ret5', 'ret10', 'ret20', 'ret60', 'ret120',
    # range position / rebound geometry
    'pos20', 'pos60', 'pos252', 'dd252', 'offlow252', 'offlow20', 'fall_depth',
    'bs_hi252', 'bs_lo252', 'bs_lo20', 'bs_hi20',
    # breakout
    'brk20', 'brk60',
    # coil / volatility
    'range20', 'range60', 'contraction', 'atr_pct', 'vol20', 'vol_ratio', 'ma_cluster', 'zs20',
    # volume
    'rvol', 'rvol5', 'vtrend', 'upvol20', 'dry3',
    # candle / circuit
    'clv', 'clv5', 'up_streak', 'dn_streak', 'lim_up10', 'lim_dn10', 'max_ret20', 'rsi14', 'rsi3',
    # market regime
    'breadth50', 'breadth20', 'breadth200', 'breadth_chg10', 'breadth_chg3', 'adv', 'adv5',
    'mret5', 'mret20', 'mturn_ratio', 'mkt_vol20',
    # sector rotation
    'sec_flow', 'sec_rs5', 'sec_rs20', 'sec_breadth_rel',
    # cross-sectional
    'rk_ret5', 'rk_ret20', 'rk_ret60', 'rk_rvol', 'rk_turn', 'rk_range20', 'rs20', 'rs60',
    # misc
    'illiq20', 'log_price', 'dow',
]
