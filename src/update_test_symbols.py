"""Synchronize Screener index constituents and their BSE codes into SQLite.

The script opens a Screener index page, discovers all constituent company pages
across the index pagination, visits each company page, and extracts its company
name and BSE security code. Results are stored in a configurable SQLite table;
the default table is ``test_symbols_niftyFLAT`` in
``data/trading_signals.db``.

Each table row contains the source ``screener_url``, ``script_name``,
``bse_symbol``, company details, and a status:

* ``ACTV`` means the company was found in the latest scrape.
* ``INACTV`` means the company was previously stored for the same URL but was
  not found in the latest scrape.

Rows are never deleted. On the first run with a new table and URL, all found
companies are inserted as ``ACTV``. On later runs with the same table and URL,
previous rows are first marked ``INACTV``; companies found again are upserted
back to ``ACTV`` and newly discovered companies are added as ``ACTV``.

The script uses the existing headed-browser profile directory but runs the
browser headlessly. It may require a valid Screener login session in that
profile. Running the script changes the selected SQLite database and performs
live web requests.

Basic usage::

    ./.venv/bin/python src/update_test_symbols.py

The default command uses::

    Screener URL: https://www.screener.in/company/CNX200INDE/
    Table name:   test_symbols_niftyFLAT
    Database:     data/trading_signals.db

To use another Screener index, table, or database::

    ./.venv/bin/python src/update_test_symbols.py \\
        --screener-url "https://www.screener.in/company/CNX500INDE/" \\
        --table-name "test_symbols_nifty500" \\
        --database "data/trading_signals.db"

Use ``--help`` to display all available options.
"""

import argparse
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import pandas as pd
from playwright.sync_api import sync_playwright

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from db_manager import DatabaseManager


PROFILE_DIR = PROJECT_ROOT / "src" / "screener_chrome_profile"
SCREENER_INDEX_URL = "https://www.screener.in/company/CNX200INDE/"
DB_PATH = PROJECT_ROOT / "data" / "trading_signals.db"
TABLE_NAME = "test_symbols_niftyFLAT"
SCRIPT_NAME = "update_test_symbols"


def parse_company_and_bse(page, fallback_name: str) -> tuple[str, str]:
    # Full company name from the page heading
    company = fallback_name.strip()
    h1 = page.locator("h1").first
    if h1.count():
        txt = re.sub(r"\s+", " ", h1.inner_text()).strip()
        if txt:
            company = txt

    # BSE code from link first, then page text fallback
    bse_code = ""
    bse_link = page.locator("a[href*='bseindia.com']").first
    if bse_link.count():
        txt = re.sub(r"\s+", " ", bse_link.inner_text()).strip()
        m = re.search(r"\b(\d{5,6})\b", txt)
        if m:
            bse_code = m.group(1)

    if not bse_code:
        body_text = page.locator("body").inner_text()
        m = re.search(r"\bBSE\s*[:\-]?\s*(\d{5,6})\b", body_text)
        if m:
            bse_code = m.group(1)

    return company, bse_code


def _page_url(index_url: str, page_number: int) -> str:
    """Return an index URL with its Screener ``page`` query parameter set."""
    parts = urlsplit(index_url)
    query = [(key, value) for key, value in parse_qsl(parts.query) if key != "page"]
    if page_number > 1:
        query.append(("page", str(page_number)))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )


def collect_constituents(page, index_url: str, max_pages: int = 100) -> list[dict[str, str]]:
    """Collect company links by walking Screener result pages sequentially.

    Screener can render only a few pagination links in the first response. Do
    not use those links to decide how far to scrape: request page 1, page 2,
    and so on until the table is empty or Screener repeats the previous page.
    This handles indexes with 25 rows per page, including a 500-company index
    that requires 20 pages.
    """
    companies: dict[str, str] = {}
    previous_page_urls: set[str] = set()
    previous_page_companies: set[str] | None = None

    for page_number in range(1, max_pages + 1):
        page_url = _page_url(index_url, page_number)
        if page_url in previous_page_urls:
            break
        previous_page_urls.add(page_url)

        page.goto(page_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_selector("#constituents table", timeout=45000)
        links = page.locator("#constituents table tbody tr a[href^='/company/']").all()
        page_companies: dict[str, str] = {}
        for link in links:
            href = link.get_attribute("href") or ""
            company_url = urljoin(index_url, href)
            company_name = re.sub(r"\s+", " ", link.inner_text()).strip()
            if company_url and company_name:
                page_companies[company_url] = company_name

        print(f"[Screener] page {page_number}: {len(page_companies)} companies")
        if not page_companies:
            break

        current_page_companies = set(page_companies)
        if current_page_companies == previous_page_companies:
            print(f"[Screener] page {page_number} repeated the previous page; stopping")
            break
        companies.update(page_companies)
        previous_page_companies = current_page_companies

    return [
        {"url": company_url, "company": company_name}
        for company_url, company_name in companies.items()
    ]


def update_test_symbols(
    index_url: str,
    db_path: Path,
    profile_dir: Path,
    table_name: str = TABLE_NAME,
    script_name: str = SCRIPT_NAME,
) -> None:
    """Scrape an index and track its current BSE symbols in a SQLite table.

    Existing ``script_name``/``bse_symbol`` rows are retained. Re-running the
    scraper marks missing rows for the same URL as ``INACTV``, updates existing
    rows to ``ACTV``, and adds newly discovered symbols as ``ACTV``.
    """
    rows = []

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=True,  # Switch to False if Screener prompts for login
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = context.new_page()
        companies = collect_constituents(page, index_url)
        print(f"Found {len(companies)} companies in {index_url}")

        for i, company_info in enumerate(companies):
            url = company_info["url"]
            fallback_name = company_info["company"]
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(800)
                company, bse_code = parse_company_and_bse(page, fallback_name)
                if bse_code:
                    rows.append({"company": company, "bse_code": bse_code})
                    print(f"[{i+1}/{len(companies)}] {company},{bse_code}")
                else:
                    print(f"[{i+1}/{len(companies)}] {company} -> BSE code not found")
            except Exception as exc:
                print(f"[{i+1}/{len(companies)}] {url} -> ERROR: {exc}")

            time.sleep(1.2)

        context.close()

    unique_rows = pd.DataFrame(rows, columns=["company", "bse_code"]).drop_duplicates(
        subset=["bse_code"]
    )
    db = DatabaseManager(str(db_path))
    existing_symbols = db.get_existing_screener_symbols(table_name)
    records = unique_rows.to_dict("records")
    new_count = 0
    existing_count = 0
    for row in records:
        bse_symbol = f"BSE_{str(row['bse_code']).strip()}"
        if bse_symbol in existing_symbols:
            existing_count += 1
            print(f"[DB] EXISTING: {bse_symbol} - {row['company']}")
        else:
            new_count += 1
            print(f"[DB] NEW: {bse_symbol} - {row['company']}")

    saved = db.upsert_screener_symbols(
        table_name, index_url, records, script_name
    )
    print(
        f"Updated {db_path} table {table_name} with {saved} ACTV companies "
        f"({new_count} new, {existing_count} existing)."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Track the current BSE constituents of a Screener index in SQLite."
    )
    parser.add_argument("--screener-url", default=SCREENER_INDEX_URL)
    parser.add_argument("--table-name", default=TABLE_NAME)
    parser.add_argument("--database", type=Path, default=DB_PATH)
    parser.add_argument("--profile-dir", type=Path, default=PROFILE_DIR)
    args = parser.parse_args()
    update_test_symbols(
        args.screener_url,
        args.database,
        args.profile_dir,
        args.table_name,
    )
