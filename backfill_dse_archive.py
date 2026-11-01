"""
Backfill stock_data for a date range from DSE's day-end archive (old.dsebd.org).

Used to close the 2026-09-24 → 2026-10-29 gap after DSE moved to www.dse.com.bd
and every www.dsebd.org page started answering 410 Gone. stocksurferbd scrapes
the same dead host, so this reads the legacy archive directly instead.

Row conventions match the live scraper (src/dse_scraper.py):
  close = LTP; open = OPENP (YCP if missing), clamped into [low, high];
  an untraded stock is stored as close/high/low = 0 with open = YCP.
Only tickers already in the live universe (PUBLIC board) are written.
Rows are upserted with is_final=1 — the archive is DSE's official end-of-day.

Usage:
    python backfill_dse_archive.py 2026-09-24 2026-10-29
"""

import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).parent))
from src.dse_scraper import insert_to_database, scrape_dse_snapshot, scrape_dse_data  # noqa: E402
from src.dse_tls import DSE_LEGACY_BASE, dse_get  # noqa: E402

ARCHIVE_URL = DSE_LEGACY_BASE + "/day_end_archive.php"


def _num(s):
    s = s.replace(',', '').strip()
    return float(s) if s else 0.0


def fetch_archive(start, end):
    """Return {date: [row dict, ...]} for every instrument in [start, end]."""
    for attempt in range(4):   # the legacy archive throws sporadic 500s
        r = dse_get(ARCHIVE_URL,
                    params={'startDate': start, 'endDate': end,
                            'inst': 'All Instrument', 'archive': 'data'},
                    headers={'User-Agent': 'Mozilla/5.0'}, timeout=120)
        if r.ok or attempt == 3:
            break
        time.sleep(5 * (attempt + 1))
    r.raise_for_status()
    soup = BeautifulSoup(r.content, 'html.parser')
    table = max(soup.find_all('table'), key=lambda t: len(t.find_all('tr')))
    # columns: # DATE CODE LTP HIGH LOW OPENP CLOSEP YCP TRADE VALUE(mn) VOLUME
    by_date = {}
    for tr in table.find_all('tr')[1:]:
        c = [td.get_text(strip=True) for td in tr.find_all('td')]
        if len(c) < 12:
            continue
        ltp, high, low = _num(c[3]), _num(c[4]), _num(c[5])
        o = _num(c[6]) or _num(c[8])
        if high > 0 and low > 0 and high >= low:
            o = min(max(o, low), high)
        by_date.setdefault(c[1], []).append({
            'ticker': c[2], 'open': o, 'high': high, 'low': low, 'close': ltp,
            'volume': int(_num(c[11])), 'trade_count': int(_num(c[9])),
            'value_mn': _num(c[10]),
        })
    return by_date


def main(start, end):
    data, _ = scrape_dse_snapshot()
    if not data:
        data, _ = scrape_dse_data()
    universe = {d['ticker'] for d in data or []}
    if len(universe) < 300:
        sys.exit(f"Could not load live universe ({len(universe)} tickers)")
    print(f"Universe: {len(universe)} tickers")

    # The archive 500s on large pages; go three days at a time.
    lo, hi = datetime.strptime(start, '%Y-%m-%d'), datetime.strptime(end, '%Y-%m-%d')
    total_days = 0
    while lo <= hi:
        chunk_end = min(lo + timedelta(days=2), hi)
        s, e = lo.strftime('%Y-%m-%d'), chunk_end.strftime('%Y-%m-%d')
        by_date = fetch_archive(s, e)
        for d in sorted(by_date):
            rows = [x for x in by_date[d] if x['ticker'] in universe]
            ok = insert_to_database(rows, d, is_final=1)
            print(f"{d}: {len(rows)} rows {'OK' if ok else 'FAILED'}")
            total_days += ok
        lo = chunk_end + timedelta(days=1)
    print(f"Done: {total_days} trading days backfilled")


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit("Usage: python backfill_dse_archive.py START END  (YYYY-MM-DD)")
    main(sys.argv[1], sys.argv[2])
