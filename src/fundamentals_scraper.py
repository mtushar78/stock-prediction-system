"""
DSE Fundamentals Scraper
Scrapes company pages from DSE website for paid-up capital, sector, etc.
Stores in the fundamentals table for use by the scoring engine.

Usage:
    python src/fundamentals_scraper.py                  # Scrape all tickers
    python src/fundamentals_scraper.py GP BATBC BXPHARMA  # Scrape specific tickers
"""

import requests
from bs4 import BeautifulSoup
import re
import sys
import time
import logging
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from src.db_manager import DatabaseManager
from src.dse_tls import DSE_LEGACY_BASE, dse_get

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Reuse the same proxy as dse_scraper
PROXY_USERNAME = "erYDey6Xgu9ansHq"
PROXY_PASSWORD = "KqiazP8y7cMZZW41"
proxy_url = f"http://{PROXY_USERNAME}:{PROXY_PASSWORD}@geo.iproyal.com:12321"
PROXIES = {"http": proxy_url, "https": proxy_url}

DSE_COMPANY_URL = DSE_LEGACY_BASE + "/displayCompany.php?name={ticker}"


def _parse_number(text: str):
    """Parse a number from DSE page text, handling commas and whitespace."""
    if not text:
        return None
    text = text.strip().replace(',', '').replace('\n', '').replace('\r', '')
    # Remove any trailing units like 'mn', '%', 'BDT'
    text = re.sub(r'[^\d.\-]', '', text)
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_dividend_series(text: str) -> dict:
    """Parse a DSE dividend history cell like
    ``"120% 2025, 110% 2024, ... 20%2006, 25%  96"`` into {year: pct}.

    Handles the page's real quirks: missing spaces ("20%2006"), double spaces,
    decimal percents ("12.50% 2015") and 2-digit years ("96" == 1996).
    Keeps the MAX per year (rare duplicate mentions)."""
    out = {}
    if not text:
        return out
    for pct_s, yr_s in re.findall(r'(\d+(?:\.\d+)?)\s*%\s*(\d{2,4})', text):
        yr = int(yr_s)
        if yr < 100:                       # 2-digit year: 96 -> 1996, 05 -> 2005
            yr += 1900 if yr >= 50 else 2000
        if not (1990 <= yr <= 2035):
            continue
        pct = float(pct_s)
        out[yr] = max(pct, out.get(yr, 0.0))
    return out


def _extract_dividends(soup) -> dict:
    """Pull the 'Cash Dividend' + 'Bonus Issue (Stock Dividend)' history rows
    from a DSE company page. Returns {year: {'cash': pct, 'stock': pct}}."""
    cash_txt = stock_txt = None
    for cell in soup.find_all(['th', 'td']):
        label = cell.get_text(strip=True).lower()
        if label == 'cash dividend' and cash_txt is None:
            sib = cell.find_next_sibling()
            cash_txt = sib.get_text(' ', strip=True) if sib else None
        elif label.startswith('bonus issue') and stock_txt is None:
            sib = cell.find_next_sibling()
            stock_txt = sib.get_text(' ', strip=True) if sib else None
    cash = _parse_dividend_series(cash_txt or '')
    stock = _parse_dividend_series(stock_txt or '')
    years = sorted(set(cash) | set(stock))
    return {y: {'cash': cash.get(y), 'stock': stock.get(y)} for y in years}


def scrape_ticker_fundamentals(ticker: str) -> dict:
    """Scrape a single ticker's company page from DSE.

    Returns dict with fundamental data, or None on failure.
    """
    url = DSE_COMPANY_URL.format(ticker=ticker)
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                      '(KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
    }

    # Retry with backoff — DSE is flaky through proxy
    last_err = None
    for attempt in range(3):
        try:
            response = dse_get(url, proxies=PROXIES, headers=headers, timeout=45)
            response.raise_for_status()
            break
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
    else:
        raise last_err

    soup = BeautifulSoup(response.content, 'html.parser')

    # DSE company pages use <th> labels with next sibling as value
    kv = {}

    # Pattern 1: <th>Label</th> followed by sibling text/element
    for th in soup.find_all('th'):
        label = th.get_text(strip=True).lower()
        next_sib = th.find_next_sibling()
        if next_sib:
            value = next_sib.get_text(strip=True)
            if label and value:
                kv[label] = value

    # Pattern 2: <td>Label</td> followed by <td>Value</td> in same row
    for tr in soup.find_all('tr'):
        tds = tr.find_all('td')
        if len(tds) >= 2:
            label = tds[0].get_text(strip=True).lower()
            value = tds[1].get_text(strip=True)
            if label and value and len(label) < 80:
                kv[label] = value

    def find_value(*keywords):
        """Find a value by matching any of the keywords in the label."""
        for key, val in kv.items():
            for kw in keywords:
                if kw in key:
                    return val
        return None

    # Extract fields
    paid_up_raw = find_value('paid-up capital', 'paid up capital')
    authorized_raw = find_value('authorized capital')
    sector = find_value('sector')
    market_category = find_value('market category')
    total_shares_raw = find_value('total no. of outstanding', 'outstanding securities')
    market_cap_raw = find_value('market capitalization')
    face_value_raw = find_value('face/par value', 'face value', 'par value')
    eps_raw = find_value('earning per share', 'eps')
    pe_raw = find_value('p/e ratio')
    nav_raw = find_value('nav per share', 'nav')

    paid_up_capital = _parse_number(paid_up_raw)
    # DSE reports paid-up capital in mn BDT. Convert to Crores (÷10).
    paid_up_capital_cr = round(paid_up_capital / 10, 2) if paid_up_capital else None

    # ---- v12: extended fundamentals for the 6-step quality screen ----
    # (sponsor holding, loans, reserves, and the annual 5-yr EPS/NAV series →
    #  EPS growth + ROE + debt/equity. The kv label-grab above mis-reads EPS, so
    #  EPS/NAV are taken from the audited annual table instead.)
    lines = [l.strip() for l in soup.get_text('\n').split('\n') if l.strip()]

    def _after(anchor):
        for i, l in enumerate(lines):
            if anchor.lower() in l.lower():
                for j in range(i + 1, min(i + 3, len(lines))):
                    v = _parse_number(lines[j])
                    if v is not None:
                        return v
        return None

    sponsor_pct = _after('Sponsor/Director:')
    st_loan = _after('Short-term loan (mn)')
    lt_loan = _after('Long-term loan (mn)')
    reserves = _after('Reserve & Surplus')

    # Audited annual table: Year | EPS | … | NAV/share | … | Profit(mn). Per year,
    # EPS = first numeric, NAV = numeric just before the first ≥1000 (profit, mn).
    eps_latest = nav_latest = eps_growth_pa = roe = None
    annual = None
    for t in soup.find_all('table'):
        tx = t.get_text(' ', strip=True)
        if 'NAV Per Share' in tx and 'Earnings per share' in tx and '2021' in tx:
            annual = t
            break
    if annual is not None:
        years = {}
        for tr in annual.find_all('tr'):
            cells = [c.get_text(' ', strip=True) for c in tr.find_all('td')]
            if not cells:
                continue
            y = _parse_number(cells[0])
            if y is None or not (2000 <= y <= 2030):
                continue
            nums = [n for n in (_parse_number(c) for c in cells[1:]) if n is not None]
            if not nums:
                continue
            big = [i for i, n in enumerate(nums) if n >= 1000]
            eps_y = nums[0]
            nav_y = nums[big[0] - 1] if (big and big[0] >= 1) else (nums[1] if len(nums) > 1 else None)
            years[int(y)] = (eps_y, nav_y)
        if len(years) >= 2:
            ys = sorted(years)
            e0 = years[ys[0]][0]
            eps_latest, nav_latest = years[ys[-1]]
            # CAGR only when both ends are positive — a negative base raised to a
            # fractional power yields a complex number (loss-making years).
            if e0 and e0 > 0 and eps_latest and eps_latest > 0:
                eps_growth_pa = round(((eps_latest / e0) ** (1 / (len(ys) - 1)) - 1) * 100, 1)
            if eps_latest and nav_latest:
                roe = round(eps_latest / nav_latest * 100, 1)

    # Debt-to-Equity (%) = total bank loans / (paid-up capital + reserves)
    debt_to_equity = None
    equity = (paid_up_capital or 0) + (reserves or 0)
    if equity > 0 and (st_loan is not None or lt_loan is not None):
        debt_to_equity = round(((st_loan or 0) + (lt_loan or 0)) / equity * 100, 1)

    result = {
        'ticker': ticker,
        'paid_up_capital': paid_up_capital,
        'paid_up_capital_cr': paid_up_capital_cr,
        'sector': sector,
        'market_category': market_category,
        'total_shares': int(_parse_number(total_shares_raw)) if _parse_number(total_shares_raw) else None,
        'market_cap': _parse_number(market_cap_raw),
        'face_value': _parse_number(face_value_raw),
        # prefer the audited annual EPS/NAV; fall back to the (less reliable) header grab
        'eps': eps_latest if eps_latest is not None else _parse_number(eps_raw),
        'pe_ratio': _parse_number(pe_raw),
        'nav': nav_latest if nav_latest is not None else _parse_number(nav_raw),
        # v12 quality-screen fields
        'sponsor_pct': sponsor_pct,
        'reserves_mn': reserves,
        'short_term_loan_mn': st_loan,
        'long_term_loan_mn': lt_loan,
        'debt_to_equity': debt_to_equity,
        'eps_growth_pa': eps_growth_pa,
        'roe': roe,
        # per-year declared dividends (% of face value) — long-term list input
        'dividends': _extract_dividends(soup),
    }
    return result


def save_dividends(db: DatabaseManager, ticker: str, dividends: dict):
    """UPSERT per-year dividend rows. `dividends` = {year: {'cash','stock'}}."""
    if not dividends:
        return
    cursor = db.conn.cursor()
    try:
        for year, d in dividends.items():
            cursor.execute("""
                INSERT INTO dividend_history (ticker, year, cash_pct, stock_pct)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (ticker, year) DO UPDATE SET
                    cash_pct = EXCLUDED.cash_pct,
                    stock_pct = EXCLUDED.stock_pct
            """, (ticker, int(year), d.get('cash'), d.get('stock')))
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise


def save_fundamentals(db: DatabaseManager, data: dict):
    """UPSERT a single ticker's fundamentals into the DB."""
    cursor = db.conn.cursor()
    try:
        cursor.execute("""
            INSERT INTO fundamentals
            (ticker, paid_up_capital, paid_up_capital_cr, sector, market_category,
             total_shares, market_cap, face_value, eps, pe_ratio, nav,
             sponsor_pct, reserves_mn, short_term_loan_mn, long_term_loan_mn,
             debt_to_equity, eps_growth_pa, roe, last_updated)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s,
                    to_char(NOW(), 'YYYY-MM-DD HH24:MI:SS'))
            ON CONFLICT (ticker) DO UPDATE SET
                paid_up_capital = EXCLUDED.paid_up_capital,
                paid_up_capital_cr = EXCLUDED.paid_up_capital_cr,
                sector = EXCLUDED.sector,
                market_category = EXCLUDED.market_category,
                total_shares = EXCLUDED.total_shares,
                market_cap = EXCLUDED.market_cap,
                face_value = EXCLUDED.face_value,
                eps = EXCLUDED.eps,
                pe_ratio = EXCLUDED.pe_ratio,
                nav = EXCLUDED.nav,
                sponsor_pct = EXCLUDED.sponsor_pct,
                reserves_mn = EXCLUDED.reserves_mn,
                short_term_loan_mn = EXCLUDED.short_term_loan_mn,
                long_term_loan_mn = EXCLUDED.long_term_loan_mn,
                debt_to_equity = EXCLUDED.debt_to_equity,
                eps_growth_pa = EXCLUDED.eps_growth_pa,
                roe = EXCLUDED.roe,
                last_updated = EXCLUDED.last_updated
        """, (
            data['ticker'],
            data.get('paid_up_capital'),
            data.get('paid_up_capital_cr'),
            data.get('sector'),
            data.get('market_category'),
            data.get('total_shares'),
            data.get('market_cap'),
            data.get('face_value'),
            data.get('eps'),
            data.get('pe_ratio'),
            data.get('nav'),
            data.get('sponsor_pct'),
            data.get('reserves_mn'),
            data.get('short_term_loan_mn'),
            data.get('long_term_loan_mn'),
            data.get('debt_to_equity'),
            data.get('eps_growth_pa'),
            data.get('roe'),
        ))
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise


def get_missing_tickers(db: DatabaseManager) -> list:
    """Return tickers that are in stock_data but NOT in fundamentals (or have NULL paid_up_capital)."""
    cursor = db.conn.cursor()
    try:
        cursor.execute("""
            SELECT DISTINCT s.ticker FROM stock_data s
            LEFT JOIN fundamentals f ON s.ticker = f.ticker
            WHERE f.ticker IS NULL OR f.paid_up_capital IS NULL
            ORDER BY s.ticker
        """)
        return [row[0] for row in cursor.fetchall()]
    except Exception:
        db.conn.rollback()
        raise


def scrape_all(tickers: list = None, delay: float = 1.5, retry_failed: bool = False):
    """Scrape fundamentals for all (or specified) tickers.

    Args:
        tickers: List of tickers to scrape. If None, scrapes all from DB.
        delay: Seconds between requests (rate limiting).
        retry_failed: If True, only scrape tickers missing from fundamentals table.
    """
    db = DatabaseManager()

    if tickers is None:
        if retry_failed:
            tickers = get_missing_tickers(db)
            print(f"Retry mode: {len(tickers)} tickers missing fundamentals")
        else:
            tickers = db.get_all_tickers()

    total = len(tickers)
    success = 0
    failed = 0
    failed_list = []

    print(f"Scraping fundamentals for {total} tickers...")
    print("=" * 60)

    for i, ticker in enumerate(tickers, 1):
        print(f"[{i}/{total}] {ticker}", end=" ... ", flush=True)
        try:
            data = scrape_ticker_fundamentals(ticker)
            save_fundamentals(db, data)
            save_dividends(db, ticker, data.get('dividends') or {})
            cap = data.get('paid_up_capital_cr')
            sector = data.get('sector', '?')
            ndiv = len(data.get('dividends') or {})
            print(f"OK (cap={cap} Cr, sector={sector}, div_years={ndiv})")
            success += 1
        except Exception as e:
            print(f"FAILED: {e}")
            failed += 1
            failed_list.append(ticker)

        if i < total:
            time.sleep(delay)

    db.close()

    print("\n" + "=" * 60)
    print(f"Success: {success}/{total}")
    print(f"Failed:  {failed}/{total}")
    if failed_list:
        print(f"Failed tickers: {', '.join(failed_list[:20])}"
              + (f" ... +{len(failed_list)-20} more" if len(failed_list) > 20 else ""))
    print("=" * 60)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == '--retry':
        # Retry only tickers missing from fundamentals table
        scrape_all(retry_failed=True, delay=2.0)
    elif len(sys.argv) > 1:
        # Scrape specific tickers
        scrape_all(tickers=[t.upper() for t in sys.argv[1:]])
    else:
        # Scrape all
        scrape_all()
