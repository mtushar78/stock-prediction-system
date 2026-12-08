"""EXIT-PLAN STUDY — which sell rule (target price + hold-until date) actually pays?

The portfolio page shows, for every holding, a TARGET PRICE and a HOLD-UNTIL
DATE (src/exit_planner.py). This script is where those rules were chosen: the
ENTRY is held fixed and only the EXIT varies, on the same out-of-sample trades
the Buy Radar was validated on (outputs/research/opp_oos.pkl, 2018-2026).

Trade model — identical to opp_research.simulate_trades:
  signal at the close of day t -> buy during day t+1 at (H+L+C)/3 -> shares
  mature T+2, so the first possible sale is day t+3 -> exit by the rule ->
  minus 1.0% round-trip cost. Limit-up-locked buy days count as NOT FILLED.
  Stop and target are resting orders (filled intraday at their price, or at
  the bar's mid if it gapped through). Any exit DECIDED from a close (light
  turned RED, model score collapsed, trend broke) is filled the NEXT day at
  that day's typical price — nothing is sold at a price already gone.

Entry sets:
  RADAR      the Buy Radar buy list (GREEN day, score top 10%, win chance >= 50%)
  ANY_GREEN  any buyable stock on a GREEN day   (an "own pick" on a good day)
  ANY        any buyable stock, any day         (an "own pick", no filter)

Run (research venv — same one that wrote the pickles):
  python exit_plan_study.py            # full sweep
  python exit_plan_study.py quick      # baselines only
  python exit_plan_study.py final      # the shipped plan vs the old rules, per year
  python exit_plan_study.py parity     # does src/exit_planner.replay() == this simulator?
                                       # (run after ANY change to the live rules)
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

from opp_research import COST, MIN_BARS, OUT_DIR, load_history  # noqa: E402
from src.opp_features import _rsi, adjust_ohlc, clean_ohlc  # noqa: E402

OOS_PATH = OUT_DIR / 'opp_oos.pkl'
KMAX = 92                      # longest path any rule may need (90-session hold + next-day fill)
BUY_MIN_SCORE, BUY_MIN_PWIN = 0.90, 0.50
RNG = np.random.default_rng(7)


# --------------------------------------------------------------------------- #
# Flat price store: every ticker's adjusted bars laid end to end
# --------------------------------------------------------------------------- #
def build_store():
    hist = load_history()
    oos = pd.read_pickle(OOS_PATH)
    oos['date'] = oos['date'].astype(str)
    oos['ticker'] = oos['ticker'].astype(str)
    dates = sorted({d for g in hist.values() for d in g['date']})
    did = {d: i for i, d in enumerate(dates)}

    cols = {k: [] for k in ('H', 'L', 'C', 'V', 'SMA20', 'SMA50', 'SMA200', 'DD120', 'SD20', 'ATR', 'ATRP',
                            'RSI', 'REV', 'DID', 'END')}
    keys_t, keys_d = [], []
    pos = 0
    for tk, g in hist.items():
        if len(g) < MIN_BARS:
            continue
        o, h, l, c = clean_ohlc(g['open'].to_numpy(), g['high'].to_numpy(),
                                g['low'].to_numpy(), g['close'].to_numpy())
        v = g['volume'].to_numpy(dtype=float)
        o, h, l, c, _f, _g = adjust_ohlc(o, h, l, c)
        pc = np.concatenate(([np.nan], c[:-1]))
        tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
        tr[0] = h[0] - l[0]
        atr = pd.Series(tr).rolling(14).mean().to_numpy()          # == opp_features 'atr'
        sma20 = pd.Series(c).rolling(20).mean().to_numpy()
        sma50 = pd.Series(c).rolling(50).mean().to_numpy()
        sd20 = pd.Series(c).rolling(20).std().to_numpy()
        rsi = _rsi(c, 14)
        n = len(c)
        # the dashboard REVERSAL signal (src/analyzer.calculate_reversal_signal), first day only
        c_raw = g['close'].to_numpy(dtype=float)
        av20 = pd.Series(v).rolling(20).mean().to_numpy()
        hi120 = pd.Series(h).rolling(120).max().to_numpy()
        with np.errstate(divide='ignore', invalid='ignore'):
            fire = ((rsi < 30.0) & (c > pc) & (v / av20 >= 1.25) & (c / hi120 - 1.0 <= -0.15)
                    & (av20 >= 50000) & (c_raw >= 5.0))
        fire = np.nan_to_num(fire, nan=0.0).astype(bool)
        fresh = fire & ~np.concatenate(([False], fire[:-1]))
        cols['SMA50'].append(sma50); cols['SD20'].append(sd20); cols['RSI'].append(rsi)
        cols['SMA200'].append(pd.Series(c).rolling(200).mean().to_numpy())
        with np.errstate(divide='ignore', invalid='ignore'):
            cols['DD120'].append(c / hi120 - 1.0)
        cols['REV'].append(fresh)
        cols['H'].append(h); cols['L'].append(l); cols['C'].append(c); cols['V'].append(v)
        cols['SMA20'].append(sma20); cols['ATR'].append(atr); cols['ATRP'].append(atr / c)
        cols['DID'].append(np.array([did[d] for d in g['date']], dtype=np.int32))
        cols['END'].append(np.full(n, pos + n, dtype=np.int64))
        keys_t.append(np.full(n, tk, dtype=object)); keys_d.append(g['date'].to_numpy())
        pos += n
    S = {k: np.concatenate(v) for k, v in cols.items()}
    S['TP'] = (S['H'] + S['L'] + S['C']) / 3.0
    S['REV'] = S['REV'].astype(bool)
    key = pd.DataFrame({'ticker': np.concatenate(keys_t), 'date': np.concatenate(keys_d)})
    key['flat'] = np.arange(len(key))

    # model view per stock-day (NaN where the walk-forward never scored it)
    m = key.merge(oos[['ticker', 'date', 'score', 'p_win', 'buyable', 'light']],
                  on=['ticker', 'date'], how='left')
    S['SCORE'] = m['score'].to_numpy(dtype=float)
    S['PWIN'] = m['p_win'].to_numpy(dtype=float)

    # market light per date -> flat
    day_light = oos.groupby('date')['light'].first()
    red_by_date = np.zeros(len(dates), dtype=bool)
    green_by_date = np.zeros(len(dates), dtype=bool)
    for d, li in day_light.items():
        red_by_date[did[d]] = (li == 'RED')
        green_by_date[did[d]] = (li == 'GREEN')
    run = np.zeros(len(dates), dtype=np.int32)                    # consecutive RED closes
    for i in range(len(dates)):
        run[i] = (run[i - 1] + 1 if i else 1) if red_by_date[i] else 0
    b50 = np.full(len(dates), np.nan)
    for d, x in oos.groupby('date')['breadth50'].first().items():
        b50[did[d]] = x
    S['B50'] = b50[S['DID']]
    S['RED'] = red_by_date[S['DID']]
    S['REDRUN'] = run[S['DID']]
    S['GREEN'] = green_by_date[S['DID']]

    # entries (signal bars) with a complete KMAX-bar future inside the same ticker
    ok = m['flat'].to_numpy() + 1 + KMAX < S['END']
    buyable = m['buyable'].fillna(False).to_numpy(dtype=bool) & ok & np.isfinite(S['SCORE'])
    grade = buyable & (S['SCORE'] >= BUY_MIN_SCORE) & (S['PWIN'] >= BUY_MIN_PWIN)
    year = m['date'].str[:4].to_numpy()
    flat = m['flat'].to_numpy()
    rev = S['REV'] & ok & (m['date'].to_numpy() >= '2018-01-01')
    sets = {
        'RADAR': flat[grade & S['GREEN']],
        'REVERSAL': flat[rev],
        'REVERSAL_SEASON(b50<45)': flat[rev & (S['B50'] < 45)],
        'ANY_GREEN': flat[buyable & S['GREEN']],
        'ANY': flat[buyable],
    }
    with np.errstate(invalid='ignore'):
        down = (S['C'] < S['SMA50']) & (S['C'] < S['SMA200'])
        up = (S['C'] > S['SMA50']) & (S['C'] > S['SMA200'])
        sets['ANY·downtrend (under 50d & 200d avg)'] = flat[buyable & down]
        sets['ANY·uptrend (over 50d & 200d avg)'] = flat[buyable & up]
        sets['ANY·oversold (RSI<35)'] = flat[buyable & (S['RSI'] < 35)]
        sets['ANY·fallen (25%+ under 120d high)'] = flat[buyable & (S['DD120'] <= -0.25)]
        sets['ANY·fallen & turning (25%+ down, over 20d avg)'] = flat[buyable & (S['DD120'] <= -0.25)
                                                                       & (S['C'] > S['SMA20'])]
    for k in list(sets):
        if len(sets[k]) > 120_000:
            sets[k] = np.sort(RNG.choice(sets[k], 120_000, replace=False))
    S['YEAR'] = year
    return S, sets


# --------------------------------------------------------------------------- #
# One exit rule over a set of entries (vectorised across entries, loop over days)
# --------------------------------------------------------------------------- #
WHY = {1: 'stop', 2: 'target', 3: 'date', 5: 'signal'}


def simulate(S, s, pol):
    H, L, C, V, TP = S['H'], S['L'], S['C'], S['V'], S['TP']
    e = s + 1
    E = TP[e]
    n = len(s)
    with np.errstate(divide='ignore', invalid='ignore'):
        locked = (H[e] == L[e]) & (C[e] / C[s] - 1.0 >= 0.085)
    filled = ~locked & (V[e] > 0) & (E > 0)
    alive = filled.copy()
    ex = np.full(n, np.nan)
    hb = np.full(n, np.nan)
    why = np.zeros(n, dtype=np.int8)
    hz = np.full(n, pol['H'], dtype=np.int32)
    stop = pol.get('stop')
    stop_px = E * (1.0 - stop) if stop else np.zeros(n)
    sig = S['ATRP'][s]
    tm = pol.get('tmode')
    if tm == 'fixed':
        tgt = E * (1.0 + pol['t'])
    elif tm in ('vol', 'decay'):
        tgt = E * (1.0 + pol['m'] * sig * np.sqrt(pol['H']))
        if pol.get('tmin'):
            tgt = np.maximum(tgt, E * (1.0 + pol['tmin']))
    else:
        tgt = np.full(n, np.inf)
    tfloor = E * (1.0 + pol.get('tmin', 0.0))
    tcap = E * (1.0 + pol['tcap']) if pol.get('tcap') else np.full(n, np.inf)
    tgt0 = tgt.copy()
    locked_in = np.zeros(n, dtype=bool)
    pend = np.zeros(n, dtype=bool)
    peak = E.copy()
    ext = pol.get('ext') or ()
    step, hmax = pol.get('ext_step', 10), pol.get('Hmax', 60)

    for k in range(1, KMAX + 1):
        if not alive.any():
            break
        b = e + k
        hk, lk, ck = H[b], L[b], C[b]
        if tm == 'stretch':                            # x% above YESTERDAY's 20-day average
            tgt = np.minimum(np.maximum(S['SMA20'][b - 1] * (1.0 + pol['x']), tfloor), tcap)
        elif tm == 'stretch50':                        # x% above yesterday's 50-day average
            tgt = np.minimum(np.maximum(S['SMA50'][b - 1] * (1.0 + pol['x']), tfloor), tcap)
        elif tm == 'band':                             # z std-devs above yesterday's 20-day average
            tgt = np.minimum(np.maximum(S['SMA20'][b - 1] + pol['z'] * S['SD20'][b - 1], tfloor), tcap)
        tgt_live = tgt
        if pol.get('t_if_score_below') is not None:    # target only "on" while the model has cooled
            with np.errstate(invalid='ignore'):
                on = S['SCORE'][b - 1] < pol['t_if_score_below']
            tgt_live = np.where(on, tgt, np.inf)
        if k >= 2:                                     # T+2: first sale on d0+2
            m_ = alive & pend
            ex[m_] = TP[b][m_]; hb[m_] = k; why[m_] = 5; alive &= ~m_
            m_ = alive & (lk <= stop_px)
            ex[m_] = np.where(hk[m_] < stop_px[m_], (hk[m_] + lk[m_]) / 2.0, stop_px[m_])
            hb[m_] = k; why[m_] = 1; alive &= ~m_
            m_ = alive & (hk >= tgt_live)
            ex[m_] = np.where(lk[m_] > tgt_live[m_], (hk[m_] + lk[m_]) / 2.0, tgt_live[m_])
            hb[m_] = k; why[m_] = 2; alive &= ~m_
        # ---- close of day k ----
        at = alive & (k >= hz)
        if at.any():
            grow = np.zeros(n, dtype=bool)
            if ext:
                cond = np.zeros(n, dtype=bool)
                with np.errstate(invalid='ignore'):
                    if 'trend' in ext:
                        cond |= (ck > S['SMA20'][b]) & (ck > E * (1.0 + pol.get('ext_min_gain', 0.0)))
                    if 'trend50' in ext:
                        cond |= (ck > S['SMA50'][b]) & (ck > E)
                    if 'model' in ext:
                        cond |= (S['SCORE'][b] >= pol.get('ext_score', 0.8)) & ~S['RED'][b]
                    if pol.get('ext_not_red'):
                        cond &= ~S['RED'][b]
                grow = at & cond & (hz + step <= hmax)
                hz[grow] += step
            out = at & ~grow
            ex[out] = ck[out]; hb[out] = k; why[out] = 3; alive &= ~out
        with np.errstate(invalid='ignore'):
            if pol.get('red') and k >= pol.get('red_from', 1):
                cond = S['REDRUN'][b] >= pol['red']
                if pol.get('red_only_losers'):
                    cond &= ck < E
                pend |= alive & cond
            if pol.get('mexit') is not None and k >= pol.get('mexit_from', 3):
                pend |= alive & (S['SCORE'][b] < pol['mexit'])
            if pol.get('trend_exit') and k >= pol['trend_exit']:
                pend |= alive & (ck < S['SMA20'][b])
            if pol.get('lock'):                        # (gain that arms it, gain it locks)
                arm_, keep_ = pol['lock']
                locked_in |= ck >= E * (1.0 + arm_)
                stop_px = np.where(locked_in, np.maximum(stop_px, E * (1.0 + keep_)), stop_px)
            if pol.get('hot'):                         # (RSI level, min gain) -> sell next day
                rs_, g_ = pol['hot']
                pend |= alive & (S['RSI'][b] >= rs_) & (ck >= E * (1.0 + g_))
            if pol.get('old_live'):                    # the portfolio page's v3 rules (replaced by this study)
                peak = np.maximum(peak, ck)
                mult = np.where(S['RSI'][b] > 80, 1.0, np.where(S['RSI'][b] > 70, 1.5, 2.0))
                pend |= alive & (ck <= peak - mult * S['ATR'][b])          # ATR trailing stop
                if k >= 8:                                                 # "zombie": >10 calendar days, gain < 2%
                    pend |= alive & (ck < E * 1.02)
            if pol.get('gain_cool'):                   # (gain, score) -> big gain + model cooled: sell
                g_, sc_ = pol['gain_cool']
                pend |= alive & (ck >= E * (1.0 + g_)) & (S['SCORE'][b] < sc_)
            if pol.get('crack'):                       # (stretch over 20d avg, min gain): arm, then sell on first down close
                x_, g_ = pol['crack']
                hot_now = (ck >= S['SMA20'][b] * (1.0 + x_)) & (ck >= E * (1.0 + g_))
                was_hot = locked_in.copy()
                locked_in |= hot_now
                down = ck < C[b - 1] * (1.0 - pol.get('crack_drop', 0.0))
                pend |= alive & was_hot & down
            if pol.get('ptrail'):                      # (arming gain, give-back from the highest close)
                a_, gv_ = pol['ptrail']
                peak = np.maximum(peak, ck)
                armed = peak >= E * (1.0 + a_)
                stop_px = np.where(armed, np.maximum(stop_px, peak * (1.0 - gv_)), stop_px)
            if pol.get('trail'):
                peak = np.maximum(peak, ck)
                armed = peak >= E * (1.0 + pol.get('arm', 0.0) * sig * np.sqrt(pol['H']))
                stop_px = np.where(armed, np.maximum(stop_px, peak - pol['trail'] * S['ATR'][b]), stop_px)
            if tm == 'decay':
                rem = np.maximum(hz - k, 1)
                tgt = np.minimum(tgt0, ck * (1.0 + pol['m'] * S['ATRP'][b] * np.sqrt(rem)))
    with np.errstate(divide='ignore', invalid='ignore'):
        r = ex / E - 1.0 - COST
    r[~filled] = np.nan
    return r, hb, why


def stats(r, hb, why, years):
    ok = np.isfinite(r)
    r, hb, why, years = r[ok], hb[ok], why[ok], years[ok]
    if not r.size:
        return None
    by = {y: float(r[years == y].mean() * 100) for y in sorted(set(years)) if (years == y).sum() >= 30}
    return {
        'n': int(r.size), 'win': float((r > 0).mean() * 100), 'avg': float(r.mean() * 100),
        'med': float(np.median(r) * 100), 'held': float(hb.mean()),
        'per30': float(r.mean() * 100 / hb.mean() * 30.0),
        'p_stop': float((why == 1).mean() * 100), 'p_tgt': float((why == 2).mean() * 100),
        'p_sig': float((why == 5).mean() * 100), 'by': by,
    }


def policies(quick=False):
    P = {}
    P['hold30 s15  (BASELINE: the Buy Radar exit)'] = dict(H=30, stop=.15)
    for h in (10, 20, 40, 60, 90):
        P[f'hold{h} s15'] = dict(H=h, stop=.15)
    for s_ in (.10, .20, None):
        P[f"hold30 s{int(s_ * 100) if s_ else 'NONE'}"] = dict(H=30, stop=s_)
    if quick:
        return P
    # --- fixed profit targets ---
    for t in (.10, .15, .20, .25, .30, .40, .50):
        P[f'target +{int(t * 100)}% · hold30 s15'] = dict(H=30, stop=.15, tmode='fixed', t=t)
    # --- volatility-scaled targets: m x (daily ATR%) x sqrt(30) ---
    for m in (1.0, 1.5, 2.0, 2.5, 3.0):
        P[f'vol target m={m} · hold30 s15'] = dict(H=30, stop=.15, tmode='vol', m=m)
    # --- time-decaying reservation price (far early, closer as the date nears) ---
    for m in (1.5, 2.0, 2.5, 3.0):
        P[f'decay target m={m} · hold30 s15'] = dict(H=30, stop=.15, tmode='decay', m=m)
    # --- extensions at the date ---
    for hmax in (40, 60, 90):
        P[f'extend(trend) to {hmax} · s15'] = dict(H=30, stop=.15, ext=('trend',), Hmax=hmax)
        P[f'extend(model>=.8) to {hmax} · s15'] = dict(H=30, stop=.15, ext=('model',), Hmax=hmax)
    P['extend(model>=.9) to 60 · s15'] = dict(H=30, stop=.15, ext=('model',), ext_score=.9, Hmax=60)
    P['extend(trend,not red) to 60 · s15'] = dict(H=30, stop=.15, ext=('trend',), ext_not_red=True, Hmax=60)
    P['extend(trend|model) to 60 · s15'] = dict(H=30, stop=.15, ext=('trend', 'model'), Hmax=60)
    P['extend(trend,+5% min) to 60 · s15'] = dict(H=30, stop=.15, ext=('trend',), ext_min_gain=.05, Hmax=60)
    # --- market-light exits ---
    for nred in (1, 2, 3, 5, 8):
        P[f'sell after {nred} RED close(s) · hold30 s15'] = dict(H=30, stop=.15, red=nred)
    P['sell LOSERS after 3 RED closes · hold30 s15'] = dict(H=30, stop=.15, red=3, red_only_losers=True)
    # --- model-score exits ---
    for thr in (.2, .35, .5):
        P[f'sell if score<{thr} (day>=5) · hold30 s15'] = dict(H=30, stop=.15, mexit=thr, mexit_from=5)
    # --- trend / trailing (expected to hurt — confirms the earlier finding) ---
    P['sell under 20d avg (day>=10) · hold30 s15'] = dict(H=30, stop=.15, trend_exit=10)
    P['trail 3xATR after +1 sigma · hold30 s15'] = dict(H=30, stop=.15, trail=3.0, arm=1.0)
    P['trail 4xATR after +1.5 sigma · hold60 s15'] = dict(H=60, stop=.15, trail=4.0, arm=1.5)
    return P


def policies2():
    P = {}
    P['hold30 s15  (BASELINE: the Buy Radar exit)'] = dict(H=30, stop=.15)
    P['hold20 s10 +25% (the reversal playbook)'] = dict(H=20, stop=.10, tmode='fixed', t=.25)
    P['hold20 s10'] = dict(H=20, stop=.10)
    P['hold20 s15'] = dict(H=20, stop=.15)
    P['hold30 s10 +25%'] = dict(H=30, stop=.10, tmode='fixed', t=.25)
    P['hold30 s15 +25%'] = dict(H=30, stop=.15, tmode='fixed', t=.25)
    P['hold30 s15 +40%'] = dict(H=30, stop=.15, tmode='fixed', t=.40)
    P['hold40 s15'] = dict(H=40, stop=.15)
    # spike targets: sell only when price is stretched far above its own 20-day average
    for x in (.15, .20, .25, .30, .40):
        P[f'spike: 20d avg +{int(x * 100)}% (min +10%)'] = dict(H=30, stop=.15, tmode='stretch', x=x, tmin=.10)
    for z in (2.5, 3.0, 3.5, 4.0, 5.0):
        P[f'spike: 20d avg +{z} sd (min +10%)'] = dict(H=30, stop=.15, tmode='band', z=z, tmin=.10)
    P['spike: 20d avg +25% (min +20%)'] = dict(H=30, stop=.15, tmode='stretch', x=.25, tmin=.20)
    P['spike: 20d avg +30% (min +20%)'] = dict(H=30, stop=.15, tmode='stretch', x=.30, tmin=.20)
    # overheated closes
    for rs_, g_ in ((80, .10), (85, .10), (85, .20), (90, .15)):
        P[f'sell after RSI>={rs_} close (gain>={int(g_ * 100)}%)'] = dict(H=30, stop=.15, hot=(rs_, g_))
    # profit locks (a floor, not a ceiling)
    for a_, k_ in ((.15, 0.0), (.20, .05), (.30, .10), (.40, .20)):
        P[f'lock: after +{int(a_ * 100)}% never give back below +{int(k_ * 100)}%'] = dict(
            H=30, stop=.15, lock=(a_, k_))
    # extension variants
    base = dict(H=30, stop=.15, ext=('trend',), ext_not_red=True)
    P['ext trend&notRED step10 to 60'] = dict(base, Hmax=60)
    P['ext trend&notRED step10 to 90'] = dict(base, Hmax=90)
    P['ext trend&notRED step5 to 60'] = dict(base, Hmax=60, ext_step=5)
    P['ext trend&notRED step5 to 90'] = dict(base, Hmax=90, ext_step=5)
    P['ext trend&notRED step10 to 40'] = dict(base, Hmax=40)
    P['ext trend50&notRED step10 to 60'] = dict(H=30, stop=.15, ext=('trend50',), ext_not_red=True, Hmax=60)
    P['ext trend&notRED,+5% step10 to 60'] = dict(base, Hmax=60, ext_min_gain=.05)
    P['ext trend&notRED to 60 + target +40%'] = dict(base, Hmax=60, tmode='fixed', t=.40)
    P['ext trend&notRED to 60 + target +50%'] = dict(base, Hmax=60, tmode='fixed', t=.50)
    P['ext trend&notRED to 60 + spike 20d+30%'] = dict(base, Hmax=60, tmode='stretch', x=.30, tmin=.10)
    P['ext trend&notRED to 60 + lock 30/10'] = dict(base, Hmax=60, lock=(.30, .10))
    P['ext trend&notRED to 60, s20'] = dict(base, Hmax=60, stop=.20)
    P['ext trend&notRED to 60, RED5 exit'] = dict(base, Hmax=60, red=5)
    P['ext trend&notRED to 60, RED5 exit losers'] = dict(base, Hmax=60, red=5, red_only_losers=True)
    P['ext trend&notRED to 60, RED8 exit'] = dict(base, Hmax=60, red=8)
    # reversal-style: shorter base hold + extension
    P['hold20 s10 +25%, ext trend&notRED to 40'] = dict(H=20, stop=.10, tmode='fixed', t=.25,
                                                        ext=('trend',), ext_not_red=True, Hmax=40)
    P['hold20 s10, ext trend&notRED to 40'] = dict(H=20, stop=.10, ext=('trend',), ext_not_red=True, Hmax=40)
    P['hold20 s15, ext trend&notRED to 40'] = dict(H=20, stop=.15, ext=('trend',), ext_not_red=True, Hmax=40)
    P['hold20 s15, ext trend&notRED to 60'] = dict(H=20, stop=.15, ext=('trend',), ext_not_red=True, Hmax=60)
    return P


def policies3():
    P = {}
    P['hold30 s15  (BASELINE: the Buy Radar exit)'] = dict(H=30, stop=.15)
    X = dict(H=30, stop=.15, ext=('trend',), ext_not_red=True, Hmax=60, ext_step=5)
    P['EXT5: ext trend&notRED step5 to 60'] = dict(X)
    for g_, sc_ in ((.15, .3), (.15, .5), (.25, .3), (.25, .5), (.25, .7), (.35, .5), (.35, .7)):
        P[f'EXT5 + sell if gain>={int(g_ * 100)}% & score<{sc_}'] = dict(X, gain_cool=(g_, sc_))
    for t_, sc_ in ((.20, .5), (.30, .5), (.30, .7), (.40, .7)):
        P[f'EXT5 + target +{int(t_ * 100)}% only if score<{sc_}'] = dict(X, tmode='fixed', t=t_, t_if_score_below=sc_)
    for x_, sc_ in ((.20, .5), (.25, .5), (.30, .7)):
        P[f'EXT5 + spike 20d+{int(x_ * 100)}% only if score<{sc_}'] = dict(X, tmode='stretch', x=x_, tmin=.10,
                                                                           t_if_score_below=sc_)
    for x_ in (.15, .20, .25, .30):
        P[f'EXT5 + blow-off: 20d+{int(x_ * 100)}% then 1st down close'] = dict(X, crack=(x_, .10))
    for x_, d_ in ((.20, .03), (.25, .03), (.20, .05), (.30, .05)):
        P[f'EXT5 + blow-off: 20d+{int(x_ * 100)}% then -{int(d_ * 100)}% day'] = dict(X, crack=(x_, .10), crack_drop=d_)
    for a_, gv_ in ((.25, .12), (.25, .15), (.30, .15), (.30, .20), (.40, .15), (.40, .20), (.50, .20)):
        P[f'EXT5 + after +{int(a_ * 100)}% trail {int(gv_ * 100)}% under peak close'] = dict(X, ptrail=(a_, gv_))
    for x_ in (.35, .45, .60):
        P[f'EXT5 + spike 50d avg +{int(x_ * 100)}%'] = dict(X, tmode='stretch50', x=x_, tmin=.10)
    for x_, f_ in ((.30, .25), (.35, .10), (.35, .30), (.40, .10), (.50, .10)):
        P[f'EXT5 + spike 20d+{int(x_ * 100)}% (min +{int(f_ * 100)}%)'] = dict(X, tmode='stretch', x=x_, tmin=f_)
    for t_ in (.40, .50, .60, .80):
        P[f'EXT5 + target +{int(t_ * 100)}%'] = dict(X, tmode='fixed', t=t_)
    P['EXT5 + RED8 exit'] = dict(X, red=8)
    P['EXT5 + RED5 exit'] = dict(X, red=5)
    P['EXT5 + RED10 exit'] = dict(X, red=10)
    P['EXT5 + RED8 exit (losers only)'] = dict(X, red=8, red_only_losers=True)
    P['EXT5 s20'] = dict(X, stop=.20)
    P['EXT5 no stop'] = dict(X, stop=None)
    P['EXT5 (trend|model>=.8)'] = dict(X, ext=('trend', 'model'))
    P['REV: hold20 s10 +25%'] = dict(H=20, stop=.10, tmode='fixed', t=.25)
    P['REV: hold20 s10 +25% EXT5 to 40'] = dict(H=20, stop=.10, tmode='fixed', t=.25, ext=('trend',),
                                               ext_not_red=True, Hmax=40, ext_step=5)
    P['REV: hold20 s10 +25% EXT5 to 60'] = dict(H=20, stop=.10, tmode='fixed', t=.25, ext=('trend',),
                                               ext_not_red=True, Hmax=60, ext_step=5)
    P['REV: hold20 s10 EXT5 to 60'] = dict(H=20, stop=.10, ext=('trend',), ext_not_red=True, Hmax=60, ext_step=5)
    P['REV: hold20 s15 EXT5 to 60'] = dict(H=20, stop=.15, ext=('trend',), ext_not_red=True, Hmax=60, ext_step=5)
    P['REV: hold20 s15 +25% EXT5 to 60'] = dict(H=20, stop=.15, tmode='fixed', t=.25, ext=('trend',),
                                               ext_not_red=True, Hmax=60, ext_step=5)
    P['REV: hold20 s15 +40% EXT5 to 60'] = dict(H=20, stop=.15, tmode='fixed', t=.40, ext=('trend',),
                                               ext_not_red=True, Hmax=60, ext_step=5)
    return P


def policies4():
    P = {}
    P['hold30 s15  (BASELINE: the Buy Radar exit)'] = dict(H=30, stop=.15)
    X = dict(H=30, stop=.15, ext=('trend',), ext_not_red=True, Hmax=60, ext_step=5)
    P['EXT5'] = dict(X)
    for t_ in (.15, .20, .25, .30, .40):
        P[f'EXT5 + target +{int(t_ * 100)}%'] = dict(X, tmode='fixed', t=t_)
    for x_ in (.20, .25, .30):
        P[f'EXT5 + spike 20d+{int(x_ * 100)}%'] = dict(X, tmode='stretch', x=x_, tmin=.10)
    for n_ in (8, 10, 12, 15, 20):
        P[f'EXT5 + RED{n_} exit'] = dict(X, red=n_)
    P['EXT5 + RED10 exit + target +25%'] = dict(X, red=10, tmode='fixed', t=.25)
    P['EXT5 + RED10 exit + spike 20d+25%'] = dict(X, red=10, tmode='stretch', x=.25, tmin=.10)
    Y = dict(H=20, stop=.15, ext=('trend',), ext_not_red=True, Hmax=60, ext_step=5)
    P['H20 EXT5'] = dict(Y)
    P['H20 EXT5 + target +20%'] = dict(Y, tmode='fixed', t=.20)
    P['H20 EXT5 + target +25%'] = dict(Y, tmode='fixed', t=.25)
    P['H20 EXT5 + target +25% + RED10'] = dict(Y, tmode='fixed', t=.25, red=10)
    P['H20 s10 EXT5 + target +25%'] = dict(Y, stop=.10, tmode='fixed', t=.25)
    return P


def policies5():
    P = {}
    P['hold30 s15  (BASELINE: the Buy Radar exit)'] = dict(H=30, stop=.15)
    P['OLD portfolio rules (-7%, ATR trail, zombie-10)'] = dict(H=90, stop=.07, old_live=True)
    X = dict(H=30, stop=.15, ext=('trend',), ext_not_red=True, Hmax=60, ext_step=5, red=10)
    P['TREND: H30 s15 EXT5 RED10'] = dict(X)
    P['TREND + blow-off 20d+25% (1st down close)'] = dict(X, crack=(.25, .10))
    P['TREND + blow-off 20d+30% (1st down close)'] = dict(X, crack=(.30, .10))
    P['TREND + hard spike 20d+30%'] = dict(X, tmode='stretch', x=.30, tmin=.10)
    for t_ in (.15, .20, .25, .30):
        P[f'BOUNCE: H30 s15 EXT5 RED10 + target +{int(t_ * 100)}%'] = dict(X, tmode='fixed', t=t_)
    Y = dict(H=20, stop=.15, ext=('trend',), ext_not_red=True, Hmax=60, ext_step=5, red=10)
    P['H20 s15 EXT5 RED10'] = dict(Y)
    for t_ in (.15, .20, .25, .30):
        P[f'H20 s15 EXT5 RED10 + target +{int(t_ * 100)}%'] = dict(Y, tmode='fixed', t=t_)
    Z = dict(Y, stop=.10)
    P['REV: H20 s10 EXT5 RED10'] = dict(Z)
    for t_ in (.20, .25, .30):
        P[f'REV: H20 s10 EXT5 RED10 + target +{int(t_ * 100)}%'] = dict(Z, tmode='fixed', t=t_)
    P['REV playbook: hold20 s10 +25%'] = dict(H=20, stop=.10, tmode='fixed', t=.25)
    return P


# --------------------------------------------------------------------------- #
# Guard: the live planner must decide exactly like the simulator
# --------------------------------------------------------------------------- #
def parity() -> int:
    """Replay historical trades through src/exit_planner.replay() and compare the
    exit (reason + day) with simulate(). Returns the number of differences."""
    import datetime as dt

    from src import exit_planner as xp

    S, sets = build_store()
    base = dt.date(1990, 1, 1)                 # any unique, ordered labels will do
    label = np.array([(base + dt.timedelta(days=int(i))).strftime('%Y-%m-%d')
                      for i in range(int(S['DID'].max()) + 1)])
    ends = S['END']
    starts = np.concatenate(([0], np.unique(ends)))
    live = {
        'TREND': dict(H=xp.HOLD_TREND, stop=xp.STOP_TREND / 100, ext=('trend',), ext_not_red=True,
                      Hmax=xp.HOLD_MAX, ext_step=xp.EXT_STEP, red=xp.RED_RUN,
                      crack=(xp.STRETCH / 100, xp.MIN_GAIN / 100)),
        'BOUNCE': dict(H=xp.HOLD_BOUNCE, stop=xp.STOP_BOUNCE / 100, ext=('trend',), ext_not_red=True,
                       Hmax=xp.HOLD_MAX, ext_step=xp.EXT_STEP, red=xp.RED_RUN,
                       tmode='fixed', t=xp.TARGET_BOUNCE / 100),
    }
    code = {'STOP': 1, 'TARGET': 2, 'DATE': 3, 'MARKET': 5, 'TARGET_DONE': 5}
    rng = np.random.default_rng(3)
    cache, total_bad = {}, 0

    def series(a, b):
        if (a, b) not in cache:
            d = label[S['DID'][a:b]]
            cache[(a, b)] = {
                'date': d, 'h': S['H'][a:b], 'l': S['L'][a:b], 'c': S['C'][a:b], 'f': np.ones(b - a),
                'sma20': S['SMA20'][a:b], 'idx': {x: i for i, x in enumerate(d)},
                'light': {x: ('RED' if r else 'GREEN') for x, r in zip(d, S['RED'][a:b])},
                'run': {x: int(r) for x, r in zip(d, S['REDRUN'][a:b])}}
        return cache[(a, b)]

    for kind, tag, names in (('TREND', 'OWN', ('RADAR', 'ANY')), ('BOUNCE', 'REVERSAL', ('REVERSAL', 'ANY'))):
        for name in names:
            s = sets[name]
            if len(s) > 6000:
                s = np.sort(rng.choice(s, 6000, replace=False))
            r, hb, why = simulate(S, s, live[kind])
            n = bad = 0
            for j, si in enumerate(s):
                if not np.isfinite(r[j]):
                    continue
                e = int(si) + 1
                b = int(ends[si])
                a = int(starts[np.searchsorted(starts, si, side='right') - 1])
                T = series(a, b)
                cut = min(e + KMAX + 1, b) - a              # the simulator looks KMAX bars ahead
                sess = list(T['date'][e - a + 1: cut])
                Tc = {**T, **{k: T[k][:cut] for k in ('date', 'h', 'l', 'c', 'sma20', 'f')}}
                pos = {'ticker': 'X', 'buy_price': float(S['TP'][e]), 'purchase_date': T['date'][e - a]}
                plan = xp.replay(pos, Tc, sess, T['light'], T['run'], sess[-1], True, tag)
                if plan['ended']:
                    k = sess.index(plan['ended']['date']) + 1
                    c = code[plan['code']]
                    got = (c, k + 1 if c == 5 else k)       # close-decided exits fill the next day
                else:
                    got = (0, 0)
                n += 1
                bad += got != (int(why[j]), int(hb[j]))
            total_bad += bad
            print(f"{kind:6s} plan on {name:9s}: {n:5d} trades replayed, {bad} differ from the backtest")
    print('PARITY OK' if not total_bad else f'PARITY BROKEN: {total_bad} differences')
    return total_bad


def main():
    if len(sys.argv) > 1 and sys.argv[1] == 'parity':
        sys.exit(1 if parity() else 0)
    quick = len(sys.argv) > 1 and sys.argv[1] == 'quick'
    t0 = time.time()
    S, sets = build_store()
    print(f"store built in {time.time() - t0:.0f}s — bars {len(S['C']):,}; "
          + ', '.join(f"{k} {len(v):,}" for k, v in sets.items()))
    mode = sys.argv[1] if len(sys.argv) > 1 else ''
    P = (policies2() if mode == 'sweep2' else policies3() if mode == 'sweep3'
         else policies4() if mode == 'sweep4' else policies5() if mode == 'final' else policies(quick))
    out_rows = []
    for sname, s in sets.items():
        yrs = S['YEAR'][s]
        base = None
        print("\n" + "=" * 150)
        print(f"ENTRY SET: {sname}   ({len(s):,} signals, {yrs.min()}–{yrs.max()}, net of {COST * 100:.0f}% costs)")
        print("=" * 150)
        ylist = sorted(set(yrs))
        print(f"{'exit rule':48s} {'n':>7s} {'win%':>5s} {'avg%':>6s} {'med%':>6s} {'days':>5s} {'/30d':>6s} "
              f"{'stop%':>5s} {'tgt%':>5s} {'sig%':>5s} {'yrs>':>4s}  " + ' '.join(f"{y[2:]:>5s}" for y in ylist))
        for pname, pol in P.items():
            r, hb, why = simulate(S, s, pol)
            st = stats(r, hb, why, yrs)
            if st is None:
                continue
            if base is None:
                base = st
            beat = sum(1 for y, v in st['by'].items() if v > base['by'].get(y, -1e9) + 1e-9)
            per = ' '.join(f"{st['by'].get(y, float('nan')):+5.1f}" for y in ylist)
            print(f"{pname:48s} {st['n']:7d} {st['win']:5.1f} {st['avg']:+6.2f} {st['med']:+6.2f} "
                  f"{st['held']:5.1f} {st['per30']:+6.2f} {st['p_stop']:5.1f} {st['p_tgt']:5.1f} "
                  f"{st['p_sig']:5.1f} {beat:4d}  {per}")
            out_rows.append({'set': sname, 'rule': pname, **{k: v for k, v in st.items() if k != 'by'},
                             **{f'y{y}': v for y, v in st['by'].items()}})
    pd.DataFrame(out_rows).to_csv(OUT_DIR / 'exit_plan_study.csv', index=False)
    print(f"\ndone in {time.time() - t0:.0f}s -> {OUT_DIR / 'exit_plan_study.csv'}")


if __name__ == '__main__':
    main()
