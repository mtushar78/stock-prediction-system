"""Walk-forward validation + export of the unified Buy Radar model.

WHAT THE MODEL IS
  Two gradient-boosted tree ensembles over the shared feature set in
  src/opp_features.py (coil + rebound + momentum + market regime + sector
  money-flow + DSE circuit behaviour):
    * WIN  — probability that buying tomorrow and holding 30 sessions makes
             money after 1% costs
    * RET  — the size of that 30-session net return (robust Huber loss)
  A stock's SCORE is the average of its two within-day percentile ranks among
  the day's buyable names.

THE BUY LIST (no cap on how many)
  BUY-GRADE = score in the day's top 10%  AND  win probability >= 50%.
  Both halves matter: the rank says "best of today", the probability says
  "today is actually worth buying". Top-decile names that FAIL the 50% bar
  lost 10% per trade in 2024; the ones that pass were flat-to-up every year
  but one. Typical day: ~13 names; one green day in five: none.

THE MARKET LIGHT (when to buy at all) — src/opp_features.market_light
  RED    breadth deteriorating                       -> no new buys
  AMBER  breadth holding, market below its 50-day    -> picks are break-even
  GREEN  breadth holding AND (up-trend OR washed out) -> buy the top 5
  The average DSE stock loses ~2.4% over the next 30 sessions on RED days and
  even the model's best picks lose money there.

THE EXIT (how to hold)
  30 sessions, -15% disaster stop, no profit target. See opp_research.py.

HONESTY RULES
  * Walk-forward only: to score year Y the models see data up to Y-1, minus a
    35-session purge so no training label overlaps the test year.
  * One fixed set of hyper-parameters; nothing tuned on the test years.
  * Judged on what a user would do: every buy-grade name on GREEN days, and
    a slots-limited portfolio that never re-buys a name it already holds.
  * Disclosed: the market light and the two buy-grade bars were chosen while
    looking at these same test years (about 10 light variants, a 4x6 grid of
    bars). Neighbouring settings give similar results, but expect the live
    edge to be somewhat smaller than the table.

Run (needs: pip install lightgbm — research machine only, NOT prod):
  python train_opportunity_model.py wf        # walk-forward report
  python train_opportunity_model.py report    # re-print it from the saved run
  python train_opportunity_model.py export    # train on everything + write JSON
  python train_opportunity_model.py all       # wf + report + export
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime

import numpy as np
import pandas as pd

from opp_research import COST, OUT_DIR, PRIMARY, ROOT, load_panel
from src.opp_features import FEATURES, market_light

NET = f'net_{PRIMARY}'                 # the trade the user is told to make
HELD = f'held_{PRIMARY}'
FWD = 'fwd30'                          # training target horizon
MODEL_PATH = ROOT / 'src' / 'models' / 'opportunity_model.json'
OOS_PATH = OUT_DIR / 'opp_oos.pkl'
PURGE_DAYS = 35
FIRST_TEST_YEAR = 2018
TOPK = 5
MIN_BUY_TURNOVER = 2_000_000           # BDT/day: enough traded value to get filled
BUY_MIN_SCORE = 0.90                   # top 10% of the day's buyable names
BUY_MIN_PWIN = 0.50                    # model must call it better than a coin flip

BASE = dict(learning_rate=0.03, num_leaves=15, max_depth=4, min_data_in_leaf=600,
            feature_fraction=0.5, bagging_fraction=0.7, bagging_freq=1, lambda_l2=20.0,
            max_bin=127, verbose=-1, num_threads=10, seed=7)
PARAMS_WIN = dict(BASE, objective='binary')
PARAMS_RET = dict(BASE, objective='huber', alpha=0.1)
N_ROUNDS = 350


def targets(P: pd.DataFrame):
    net = P[FWD].to_numpy(dtype=float) - COST
    y_win = np.where(np.isfinite(net), (net > 0).astype(float), np.nan)
    y_ret = np.clip(net, -0.3, 0.5)
    return y_win, y_ret


def _fit(X, y, params):
    import lightgbm as lgb
    ok = np.isfinite(y)
    ds = lgb.Dataset(X[ok], label=y[ok], feature_name=list(FEATURES))
    return lgb.train(params, ds, num_boost_round=N_ROUNDS)


def light(df: pd.DataFrame) -> np.ndarray:
    return market_light(df['breadth20'], df['breadth50'], df['breadth_chg10'], df['idx_d50'])


def buyable(df: pd.DataFrame) -> np.ndarray:
    """Rows a real buyer could act on: enough traded value, and not pinned at
    the upper circuit at the close (nothing is on offer there)."""
    locked = (df['ret1'] >= 0.09) & (df['clv'] >= 0.95)
    return ((df['turn20'] >= MIN_BUY_TURNOVER) & ~locked).to_numpy()


def add_score(O: pd.DataFrame) -> pd.DataFrame:
    """SCORE = mean within-day percentile rank of the two models, buyable names only."""
    O = O.copy()
    b = buyable(O)
    O['buyable'] = b
    for src, dst in (('p_win', 'r_win'), ('p_ret', 'r_ret')):
        O[dst] = O[src].where(b).groupby(O['date']).rank(pct=True)
    O['score'] = (O['r_win'] + O['r_ret']) / 2.0
    O['light'] = light(O)
    O['go'] = O['light'] == 'GREEN'
    return add_grade(O)


def add_grade(O: pd.DataFrame) -> pd.DataFrame:
    """grade = passes both buy-grade bars (any light); buy = grade on a GREEN day."""
    O['grade'] = (O['buyable'] & (O['score'] >= BUY_MIN_SCORE) & (O['p_win'] >= BUY_MIN_PWIN))
    O['buy'] = O['grade'] & O['go']
    O['pos'] = O['score'].where(O['grade']).groupby(O['date']).rank(ascending=False, method='first')
    return O


def walk_forward(P: pd.DataFrame, verbose=True) -> pd.DataFrame:
    P = P.sort_values(['date', 'ticker']).reset_index(drop=True)
    X = P[FEATURES].to_numpy(dtype=np.float32)
    y_win, y_ret = targets(P)
    dcol = P['date'].to_numpy()
    dates = np.array(sorted(P['date'].unique()))
    p_win = np.full(len(P), np.nan)
    p_ret = np.full(len(P), np.nan)
    for y in sorted({d[:4] for d in dates if int(d[:4]) >= FIRST_TEST_YEAR}):
        ts = f'{y}-01-01'
        prior = dates[dates < ts]
        cut = prior[-PURGE_DAYS]
        tr = dcol < cut
        te = (dcol >= ts) & (dcol < f'{int(y) + 1}-01-01')
        t0 = time.time()
        p_win[te] = _fit(X[tr], y_win[tr], PARAMS_WIN).predict(X[te])
        p_ret[te] = _fit(X[tr], y_ret[tr], PARAMS_RET).predict(X[te])
        if verbose:
            print(f"  {y}: trained on {int(tr.sum()):,} rows (..{cut}), scored {int(te.sum()):,}  [{time.time() - t0:.0f}s]")
    keep = ['ticker', 'date', 'ret1', 'clv', 'turn20', 'breadth20', 'breadth50', 'breadth_chg10', 'idx_d50',
            NET, HELD, 'net_t10s7h20', 'fwd20', 'fwd30', 'fwd40', f'cnet_{PRIMARY}']
    O = P[keep].copy()
    O['p_win'], O['p_ret'] = p_win, p_ret
    O = O[np.isfinite(O['p_win'])]
    return add_score(O)


def stats(r) -> dict:
    r = np.asarray(r, dtype=float)
    r = r[np.isfinite(r)]
    if r.size == 0:
        return {'n': 0}
    w, l = r[r > 0], r[r <= 0]
    return {'n': int(r.size), 'win': round(float((r > 0).mean() * 100), 1),
            'avg': round(float(r.mean() * 100), 2), 'med': round(float(np.median(r) * 100), 2),
            'avg_win': round(float(w.mean() * 100), 1) if w.size else None,
            'avg_loss': round(float(l.mean() * 100), 1) if l.size else None,
            'pf': round(float(w.sum() / -l.sum()), 2) if l.size and l.sum() < 0 else None}


def top_picks(O: pd.DataFrame, k=TOPK, go_only=True) -> pd.DataFrame:
    B = O[O['buyable'] & np.isfinite(O['score'])]
    if go_only:
        B = B[B['go']]
    return B.sort_values(['date', 'score'], ascending=[True, False]).groupby('date', sort=False).head(k)


def portfolio(O: pd.DataFrame, slots=5) -> dict:
    """Slots-limited book: buy the best-ranked BUY-list names not already held,
    hold each to its exit, never re-buy a name while it is held."""
    K = O[O['buy'] & np.isfinite(O[NET].to_numpy(dtype=float))]
    dates = sorted(O['date'].unique())
    by_day = {d: g.sort_values('score', ascending=False) for d, g in K.groupby('date')}
    cash, book, curve, n_tr = 1.0, [], [], 0           # book: (exit_idx, ticker, alloc, net)
    for i, d in enumerate(dates):
        keep = []
        for ex_i, tk, alloc, net in book:
            if ex_i <= i:
                cash += alloc * (1.0 + net)
            else:
                keep.append((ex_i, tk, alloc, net))
        book = keep
        equity = cash + sum(b[2] for b in book)
        free = slots - len(book)
        if free > 0 and d in by_day:
            held = {b[1] for b in book}
            for tk, hb, net in zip(by_day[d]['ticker'], by_day[d][HELD], by_day[d][NET]):
                if free <= 0:
                    break
                if tk in held:
                    continue
                alloc = min(equity / slots, cash)
                if alloc <= 1e-9:
                    break
                cash -= alloc
                book.append((i + 1 + int(hb), tk, alloc, float(net)))
                held.add(tk); free -= 1; n_tr += 1
        curve.append(cash + sum(b[2] for b in book))
    eq = pd.Series(curve, index=dates)
    by_year = {}
    for y in sorted({d[:4] for d in dates}):
        s = eq[eq.index.str[:4] == y]
        prev = eq[eq.index < s.index[0]]
        start = prev.iloc[-1] if len(prev) else 1.0
        by_year[y] = round(float((s.iloc[-1] / start - 1) * 100), 1)
    yrs = max(1e-9, len(dates) / 240.0)
    return {'slots': slots, 'cagr': round(float((eq.iloc[-1] ** (1 / yrs) - 1) * 100), 1),
            'max_dd': round(float((eq / eq.cummax() - 1).min() * 100), 1),
            'trades': n_tr, 'by_year': by_year}


def track_record(O: pd.DataFrame) -> dict:
    """The honest numbers shown in the app + emails (all out-of-sample)."""
    if 'grade' not in O.columns:
        O = add_grade(O.copy())
    all_days = O.groupby('date')['light'].first()
    O = O[np.isfinite(O[NET].to_numpy(dtype=float))]
    B = O[O['buyable']]
    U = O[O['buy']]                                     # the product: buy list, GREEN days
    G = O[O['grade']]
    per_day = U.groupby('date').size()
    green_days = int((all_days == 'GREEN').sum())
    by_year = []
    for y in sorted(O['date'].str[:4].unique()):
        u, b = U[U['date'].str[:4] == y], B[B['date'].str[:4] == y]
        by_year.append({'year': y, 'buys': stats(u[NET]), 'market': stats(b[NET])})
    top5 = top_picks(O)
    return {
        'period': f"{O['date'].min()} .. {O['date'].max()}",
        'rule': 'hold 30 sessions, -15% disaster stop, net of 1% costs',
        'buy_rule': f'GREEN light, score >= {BUY_MIN_SCORE * 100:.0f}, win probability >= {BUY_MIN_PWIN * 100:.0f}%',
        'buys': stats(U[NET]),
        'buys_first5': stats(U[U['pos'] <= 5][NET]),
        'buys_6_15': stats(U[(U['pos'] > 5) & (U['pos'] <= 15)][NET]),
        'buys_16_plus': stats(U[U['pos'] > 15][NET]),
        'buys_amber': stats(G[G['light'] == 'AMBER'][NET]),      # same bars, wrong light
        'buys_red': stats(G[G['light'] == 'RED'][NET]),
        'failed_bar': stats(O[O['go'] & O['buyable'] & (O['score'] >= BUY_MIN_SCORE)
                              & (O['p_win'] < BUY_MIN_PWIN)][NET]),
        'buys_close_entry': stats(U[f'cnet_{PRIMARY}']),
        'buys_tight_stop': stats(U['net_t10s7h20']),     # same names, +10% / -7% / 20d
        'top5_green': stats(top5[NET]),                  # plain top-5 by score, no probability bar
        'market': stats(B[NET]),                         # any buyable stock, any day
        'market_green': stats(B[B['light'] == 'GREEN'][NET]),
        'market_amber': stats(B[B['light'] == 'AMBER'][NET]),
        'market_red': stats(B[B['light'] == 'RED'][NET]),
        'light_share': {k: round(float(v * 100), 0) for k, v in
                        all_days.value_counts(normalize=True).items()},
        'days_with_buys_pct': round(float(len(per_day) / max(1, len(all_days)) * 100), 0),
        'green_days_with_buys_pct': round(float(len(per_day) / max(1, green_days) * 100), 0),
        'per_day': {'median': float(per_day.median()), 'p90': float(per_day.quantile(0.9)),
                    'max': int(per_day.max())},
        'by_year': by_year,
        'portfolio5': portfolio(O, 5),
        'portfolio10': portfolio(O, 10),
        'portfolio20': portfolio(O, 20),
    }


def report(O: pd.DataFrame):
    tr = track_record(O)
    print(f"\nOUT-OF-SAMPLE {tr['period']}   rule: {tr['rule']}\nBUY = {tr['buy_rule']}")
    rows = [('ANY buyable stock, any day', tr['market']),
            ('ANY buyable stock, GREEN days', tr['market_green']),
            ('ANY buyable stock, AMBER days', tr['market_amber']),
            ('ANY buyable stock, RED days', tr['market_red']),
            ('Same bars on RED days', tr['buys_red']),
            ('Same bars on AMBER days', tr['buys_amber']),
            ('Top 10% but FAILS the 50% bar', tr['failed_bar']),
            ('Plain top-5 by score (green)', tr['top5_green']),
            ('BUY LIST, GREEN DAYS <- the product', tr['buys']),
            ('  first 5 on the list', tr['buys_first5']),
            ('  names 6-15', tr['buys_6_15']),
            ('  names 16+', tr['buys_16_plus']),
            ('  bought at the close instead', tr['buys_close_entry']),
            ('  with a +10%/-7%/20d exit', tr['buys_tight_stop'])]
    print(f"{'':38s} {'n':>7s} {'win%':>6s} {'avg':>7s} {'median':>7s} {'avg win':>8s} {'avg loss':>9s} {'PF':>5s}")
    for lab, s in rows:
        print(f"{lab:38s} {s['n']:7d} {s['win']:6.1f} {s['avg']:+6.2f}% {s['med']:+6.2f}% "
              f"{s['avg_win']:+7.1f}% {s['avg_loss']:+8.1f}% {s['pf']:5.2f}")
    print(f"\nShare of sessions by light: {tr['light_share']}")
    print(f"Sessions with at least one buy: {tr['days_with_buys_pct']:.0f}% of all "
          f"({tr['green_days_with_buys_pct']:.0f}% of green days); names per day: {tr['per_day']}")
    print(f"\n{'year':6s} {'buys n':>8s} {'win%':>6s} {'avg':>7s}   {'market avg':>10s} {'win%':>6s}")
    for r in tr['by_year']:
        p, m = r['buys'], r['market']
        if p.get('n'):
            print(f"{r['year']:6s} {p['n']:8d} {p['win']:6.1f} {p['avg']:+6.2f}%   {m['avg']:+9.2f}% {m['win']:6.1f}")
    for key in ('portfolio5', 'portfolio10', 'portfolio20'):
        pf = tr[key]
        print(f"\nPortfolio, {pf['slots']} slots: CAGR {pf['cagr']:+.1f}%  max drawdown {pf['max_dd']:.1f}%  "
              f"trades {pf['trades']}\n   by year: {pf['by_year']}")
    return tr


def export_model(P: pd.DataFrame, O: pd.DataFrame | None = None):
    """Train both models on ALL labelled data and write the production JSON."""
    from src.opp_model import OppModel, flatten_lightgbm
    if O is None:
        O = add_grade(pd.read_pickle(OOS_PATH)) if OOS_PATH.exists() else walk_forward(P)
    P = P.sort_values(['date', 'ticker']).reset_index(drop=True)
    X = P[FEATURES].to_numpy(dtype=np.float32)
    y_win, y_ret = targets(P)
    m_win = _fit(X, y_win, PARAMS_WIN)
    m_ret = _fit(X, y_ret, PARAMS_RET)
    labelled = P.loc[np.isfinite(y_win), 'date']
    imp = pd.Series(m_win.feature_importance('gain'), index=FEATURES)
    imp = (imp / imp.sum() * 100).sort_values(ascending=False)
    blob = {
        'version': 1,
        'trained_at': datetime.now().isoformat(timespec='seconds'),
        'trained_through': str(labelled.max()),
        'train_rows': int(np.isfinite(y_win).sum()),
        'features': list(FEATURES),
        'trade': {'hold_sessions': 30, 'stop_pct': 15.0, 'cost_pct': COST * 100,
                  'min_turnover': MIN_BUY_TURNOVER, 'buy_min_score': BUY_MIN_SCORE * 100,
                  'buy_min_pwin': BUY_MIN_PWIN},
        'gate': 'src/opp_features.market_light (GREEN = buy, AMBER = careful, RED = no buys)',
        'importance': {k: round(float(v), 2) for k, v in imp.head(25).items()},
        'track_record': track_record(O),
        'models': {
            'win': {'kind': 'logit', 'trees': flatten_lightgbm(m_win)},
            'ret': {'kind': 'raw', 'trees': flatten_lightgbm(m_ret)},
        },
    }
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(MODEL_PATH, 'w', encoding='utf-8') as fh:
        json.dump(blob, fh, separators=(',', ':'))
    print(f"wrote {MODEL_PATH}  ({MODEL_PATH.stat().st_size / 1024:.0f} KB, "
          f"trained through {blob['trained_through']}, {blob['train_rows']:,} rows)")

    # Parity: the pure-numpy scorer must reproduce LightGBM exactly.
    sample = X[np.random.RandomState(0).choice(len(X), 20000, replace=False)].astype(np.float64)
    om = OppModel.load(MODEL_PATH)
    d_win = np.abs(om.predict_win(sample) - m_win.predict(sample)).max()
    d_ret = np.abs(om.predict_ret(sample) - m_ret.predict(sample)).max()
    print(f"numpy-vs-LightGBM max abs diff: win {d_win:.2e}  ret {d_ret:.2e}")
    assert d_win < 1e-6 and d_ret < 1e-6, 'numpy scorer does not match LightGBM'
    p, contrib, bias = om.contributions(sample[:200])
    raw = np.log(p / (1 - p))
    assert np.abs(contrib.sum(axis=1) + bias - raw).max() < 1e-6, 'contributions do not add up'
    print("contributions add up to the score: OK")
    print("top features by gain:", ', '.join(f"{k} {v:.1f}%" for k, v in list(blob['importance'].items())[:12]))


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'wf'
    P = load_panel()
    print(f"panel: {len(P):,} rows, {P['date'].min()} .. {P['date'].max()}, {len(FEATURES)} features")
    if cmd == 'wf':
        O = walk_forward(P)
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        O.to_pickle(OOS_PATH)
        report(O)
    elif cmd == 'report':                       # re-print from the saved walk-forward
        report(add_grade(pd.read_pickle(OOS_PATH)))
    elif cmd == 'export':
        export_model(P)
    elif cmd == 'all':
        O = walk_forward(P)
        O.to_pickle(OOS_PATH)
        report(O)
        export_model(P, O)


if __name__ == '__main__':
    main()
