"""Point-in-time audit of the three old menus on ONE common footing.

Coiled Springs, Rebounds and Momentum were each validated with a different
yardstick (30-day max gain, no test at all, 3-month returns). This runs the
EXACT production classifiers (their `_analyze_one`) on only-what-was-known
slices at weekly checkpoints, then scores every flag with the same realistic
trade (opp_research.simulate_trades: buy next day, T+2, hold 30 sessions with
a -15% disaster stop, net of 1% costs — the exit the Buy Radar recommends) and
compares it with buying any liquid stock. The old tight exit (+10% / -7% / 20
sessions) is printed alongside so neither yardstick flatters them.

Run:  python audit_three_scanners.py            (reuses cached flags)
      python audit_three_scanners.py --rebuild  (re-run the classifiers)
"""
from __future__ import annotations

import sys
import time
from multiprocessing import Pool

import numpy as np
import pandas as pd

from opp_research import OUT_DIR, PRIMARY, load_history, load_panel, load_sectors, summarize

FLAGS_PATH = OUT_DIR / 'legacy_flags.pkl'
FIRST_CP = '2019-01-01'
STEP = 5                      # every 5th session = weekly checkpoints


def _funda_maps():
    import sqlite3
    from opp_research import DB_PATH
    con = sqlite3.connect(str(DB_PATH))
    funda, divs = {}, {}
    try:
        fdf = pd.read_sql_query("SELECT * FROM fundamentals", con)
        for _, fr in fdf.iterrows():
            funda[str(fr['ticker'])] = fr.to_dict()
        ddf = pd.read_sql_query(
            "SELECT ticker, year FROM dividend_history WHERE cash_pct > 0 OR stock_pct > 0", con)
        for tk, g in ddf.groupby('ticker'):
            divs[str(tk)] = [int(y) for y in g['year'].tolist()]
    finally:
        con.close()
    return funda, divs


def _work(args):
    tk, g, sector, funda, divs, cps = args
    from src.coil_scanner import _analyze_one as coil_one
    from src.momentum_scanner import _analyze_one as momo_one
    from src.rebound_scanner import _analyze_one as reb_one
    dates = g['date'].to_numpy()
    gm = g.copy()
    gm['date'] = pd.to_datetime(gm['date'])
    out = []
    for cp in cps:
        pos = int(np.searchsorted(dates, cp, side='right') - 1)
        if pos < 120 or dates[pos] != cp:
            continue                       # only days the ticker actually traded
        rec = {'ticker': tk, 'date': cp}
        sub = g.iloc[:pos + 1]
        try:
            r = coil_one(tk, sub, sector)
        except Exception:
            r = None
        if r:
            rec.update(coil=True, coil_tier=r['tier'], coil_stage=r['stage'],
                       coil_score=r['score'], coil_grade=r['grade'])
        try:
            r = reb_one(tk, sub, sector)
        except Exception:
            r = None
        if r:
            rec.update(reb=True, reb_stage=r['stage'], reb_score=r['score'],
                       reb_grade=r['grade'])
        try:
            r = momo_one(tk, gm.iloc[:pos + 1], sector, funda, divs, int(cp[:4]), None)
        except Exception:
            r = None
        if r:
            rec.update(momo=True, momo_stage=r['stage'], momo_entry=r['entry_status'],
                       momo_score=r['score'], momo_grade=r['grade'],
                       momo_funda=bool(r['techno_funda_pass']),
                       momo_trigger=bool(r['breakout_trigger']))
        if len(rec) > 2:
            out.append(rec)
    return out


def build_flags() -> pd.DataFrame:
    hist = load_history()
    sectors = load_sectors()
    funda, divs = _funda_maps()
    all_dates = sorted({d for g in hist.values() for d in g['date'].to_numpy()})
    cps = [d for d in all_dates if d >= FIRST_CP][::STEP]
    print(f"{len(hist)} tickers x {len(cps)} weekly checkpoints ({cps[0]} .. {cps[-1]})")
    tasks = [(tk, g, sectors.get(tk), funda.get(tk), divs.get(tk), cps)
             for tk, g in hist.items() if len(g) >= 150]
    t0 = time.time()
    recs = []
    with Pool(10) as pool:
        for i, part in enumerate(pool.imap_unordered(_work, tasks, chunksize=4)):
            recs.extend(part)
    print(f"classified in {time.time() - t0:.0f}s -> {len(recs):,} flagged rows")
    F = pd.DataFrame(recs)
    for col in ('coil', 'reb', 'momo', 'momo_funda', 'momo_trigger'):
        F[col] = F[col].fillna(False).astype(bool) if col in F else False
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    F.to_pickle(FLAGS_PATH)
    return F


def table(title, groups, col):
    print(f"\n== {title} ==")
    print(f"{'bucket':34s} {'n':>7s} {'win%':>6s} {'avg net':>8s} {'median':>8s} {'PF':>5s}")
    for label, sub in groups:
        s = summarize(sub, col)
        if not s.get('n'):
            continue
        print(f"{label:34s} {s['n']:7d} {s['win%']:6.1f} {s['avg%']:+7.2f}% {s['med%']:+7.2f}% {s['pf']:5.2f}")


def main():
    rebuild = '--rebuild' in sys.argv
    F = build_flags() if (rebuild or not FLAGS_PATH.exists()) else pd.read_pickle(FLAGS_PATH)
    P = load_panel()
    col = f'net_{PRIMARY}'
    keep = ['ticker', 'date', col, 'net_t10s7h20', 'net_t8s6h10', 'net_t15s8h30', 'fwd5', 'fwd10',
            'fwd20', 'mfe20', 'mae20', 'breadth50', 'breadth20', 'breadth_chg10', 'idx_d50']
    keep = list(dict.fromkeys(keep))
    cps = set(F['date'].unique())
    U = P.loc[P['date'].isin(cps), keep]                 # the universe on the same days
    M = U.merge(F, on=['ticker', 'date'], how='left')
    for c in ('coil', 'reb', 'momo', 'momo_trigger', 'momo_funda'):
        M[c] = M[c].fillna(False).astype(bool)
    M = M[np.isfinite(M[col].to_numpy(dtype=float))]
    print(f"\nTrade: buy next day, T+2, hold 30 sessions, -15% disaster stop, net of 1% costs")
    print(f"{len(M):,} liquid (ticker, checkpoint) rows with a known outcome, "
          f"{M['date'].min()} .. {M['date'].max()}")

    s2 = M['momo_stage'].isin(['EARLY_STAGE_2', 'STAGE_2'])
    buy_setup = M['momo'] & M['momo_trigger'] & s2
    table("HEADLINE: each menu vs buying anything", [
        ("ANY liquid stock (baseline)", M),
        ("Coiled Springs (any)", M[M.coil]),
        ("Rebounds (any)", M[M.reb]),
        ("Momentum list (Stage 1/2)", M[M.momo & M.momo_stage.isin(['EARLY_STAGE_2', 'STAGE_2', 'STAGE_1'])]),
        ("Momentum BUY SETUP (trigger+S2)", M[buy_setup]),
    ], col)
    table("COILED SPRINGS", [
        *[(f"tier {t}", M[M.coil & (M.coil_tier == t)]) for t in ('TIGHT', 'WIDE')],
        *[(f"stage {s}", M[M.coil & (M.coil_stage == s)]) for s in ('COILED', 'CREEPING', 'IGNITING')],
        *[(f"grade {g}", M[M.coil & (M.coil_grade == g)]) for g in 'ABCD'],
        ("TIGHT + IGNITING", M[M.coil & (M.coil_tier == 'TIGHT') & (M.coil_stage == 'IGNITING')]),
    ], col)
    table("REBOUNDS", [
        *[(f"stage {s}", M[M.reb & (M.reb_stage == s)]) for s in ('FRESH', 'EARLY', 'TURNING')],
        *[(f"grade {g}", M[M.reb & (M.reb_grade == g)]) for g in 'ABCD'],
    ], col)
    table("MOMENTUM", [
        *[(f"stage {s}", M[M.momo & (M.momo_stage == s)]) for s in
          ('EARLY_STAGE_2', 'STAGE_2', 'STAGE_1', 'NEUTRAL', 'STAGE_3', 'STAGE_4')],
        *[(f"entry {s}", M[M.momo & (M.momo_entry == s)]) for s in
          ('TRIGGER', 'LAUNCHPAD', 'PULLBACK', 'EXTENDED', 'WAITING')],
        ("trigger outside Stage 2", M[M.momo & M.momo_trigger & ~s2]),
        ("BUY SETUP + funda pass", M[buy_setup & M.momo_funda]),
        ("BUY SETUP + funda fail", M[buy_setup & ~M.momo_funda]),
        *[(f"grade {g}", M[M.momo & (M.momo_grade == g)]) for g in 'ABCD'],
    ], col)
    n_flags = M.coil.astype(int) + M.reb.astype(int) + buy_setup.astype(int)
    table("OVERLAP (same stock on several lists)", [
        ("on no list", M[n_flags == 0]),
        ("on exactly 1 list", M[n_flags == 1]),
        ("on 2+ lists", M[n_flags >= 2]),
        ("coil + momentum BUY SETUP", M[M.coil & buy_setup]),
        ("coil + rebound", M[M.coil & M.reb]),
    ], col)

    print("\n== DO THE SCORES RANK? (Spearman of score vs net trade return) ==")
    for name, flag, sc in (('coil', M.coil, 'coil_score'), ('rebound', M.reb, 'reb_score'),
                           ('momentum', M.momo, 'momo_score')):
        sub = M.loc[flag, [sc, col]].dropna()
        rho = sub[sc].rank().corr(sub[col].rank()) if len(sub) > 30 else float('nan')
        top = sub[sub[sc] >= sub[sc].quantile(0.8)][col].mean() * 100
        bot = sub[sub[sc] <= sub[sc].quantile(0.2)][col].mean() * 100
        print(f"{name:10s} rho={rho:+.3f}   top-20% score avg {top:+.2f}%   bottom-20% avg {bot:+.2f}%")

    M['year'] = M['date'].str[:4]
    print("\n== BY YEAR (avg net % per trade | n) ==")
    cols = {'baseline': M.index == M.index, 'coil': M.coil, 'rebound': M.reb, 'momo BUY SETUP': buy_setup}
    print(f"{'year':6s}" + "".join(f"{k:>22s}" for k in cols))
    for y, sub in M.groupby('year'):
        line = f"{y:6s}"
        for k, mask in cols.items():
            r = sub.loc[mask[sub.index] if hasattr(mask, 'loc') else slice(None), col]
            line += f"{(r.mean() * 100):+13.2f}% |{len(r):6d}" if len(r) else f"{'-':>22s}"
        print(line)

    print("\n== BY MARKET BREADTH (% of stocks above their 50-day avg) ==")
    bins = [(0, 30, '<30 washed out'), (30, 45, '30-45 weak'), (45, 65, '45-65 mixed'), (65, 101, '65+ strong')]
    print(f"{'breadth':16s}" + "".join(f"{k:>22s}" for k in cols))
    for lo, hi, lab in bins:
        sub = M[(M.breadth50 >= lo) & (M.breadth50 < hi)]
        line = f"{lab:16s}"
        for k, mask in cols.items():
            r = sub.loc[mask[sub.index] if hasattr(mask, 'loc') else slice(None), col]
            line += f"{(r.mean() * 100):+13.2f}% |{len(r):6d}" if len(r) else f"{'-':>22s}"
        print(line)

    print("\n== SAME FLAGS, OTHER EXITS (avg net %) ==")
    print(f"{'bucket':30s} {'hold30/-15':>11s} {'+10/-7/20d':>11s} {'+8/-6/10d':>10s} {'+15/-8/30d':>11s} {'raw 10d':>8s} {'raw 20d':>8s}")
    for label, sub in (("baseline", M), ("coil", M[M.coil]), ("rebound", M[M.reb]),
                       ("momo list", M[M.momo]), ("momo BUY SETUP", M[buy_setup])):
        print(f"{label:30s} {sub[col].mean() * 100:+10.2f}% {sub['net_t10s7h20'].mean() * 100:+10.2f}% "
              f"{sub['net_t8s6h10'].mean() * 100:+9.2f}% "
              f"{sub['net_t15s8h30'].mean() * 100:+10.2f}% {(sub['fwd10'].mean() - 0.01) * 100:+7.2f}% "
              f"{(sub['fwd20'].mean() - 0.01) * 100:+7.2f}%")

    # Does the Buy Radar's market light rescue the old menus?
    from src.opp_features import market_light
    lights = np.asarray(market_light(M['breadth20'], M['breadth50'], M['breadth_chg10'], M['idx_d50']))
    print()
    print("== BY MARKET LIGHT (avg net %, win %, n) ==")
    print(f"{'bucket':20s}" + "".join(f"{k:>26s}" for k in ('GREEN', 'AMBER', 'RED')))
    for label, mask in (("baseline", np.ones(len(M), dtype=bool)), ("coil", M['coil'].to_numpy()),
                        ("rebound", M['reb'].to_numpy()), ("momo list", M['momo'].to_numpy()),
                        ("momo BUY SETUP", np.asarray(buy_setup))):
        line = f"{label:20s}"
        for li in ('GREEN', 'AMBER', 'RED'):
            r = M.loc[mask & (lights == li), col]
            line += (f"{r.mean() * 100:+9.2f}% {(r > 0).mean() * 100:5.1f}% {len(r):7d}" if len(r)
                     else f"{'-':>26s}")
        print(line)


if __name__ == '__main__':
    main()
