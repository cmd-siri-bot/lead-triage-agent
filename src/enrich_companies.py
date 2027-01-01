"""Free public facts for every company in companies_seed.csv: what they do, and their revenue.

  1. The company's homepage title and description, and whether it has a careers page.
  2. The Wikipedia summary, kept only when the article is about a company. "Asana" is also
     a yoga posture, and "Caterpillar" is also a caterpillar.
  3. Annual revenue from SEC filings, for public companies.

Results are stored in enrichment.db by domain and reused. This step is slow and rarely
needed, so triage.py does not run it.

    python src/enrich_companies.py [--refresh] [--limit N]
"""

import argparse
import json
import os
import re
import sqlite3
import time
from datetime import date

import requests
from bs4 import BeautifulSoup

import paths

TICKER_CACHE = paths.DATA / "sec_company_tickers.json"
# The SEC asks automated clients to say who they are. Set SEC_USER_AGENT to your name and email.
SEC_USER_AGENT = os.environ.get("SEC_USER_AGENT") or "Mozilla/5.0 (compatible; lead-triage-bot/1.0)"
SITE_USER_AGENT = "Mozilla/5.0 (compatible; lead-triage-bot/1.0)"

SEC_RATE_LIMIT_DELAY = 0.15  # SEC allows 10 req/s; stay comfortably under it
SITE_TIMEOUT = 10
WIKI_TIMEOUT = 10
SEC_TIMEOUT = 15

CAREERS_HINTS = re.compile(r"career|jobs|join.?us|we.?re.?hiring", re.IGNORECASE)
HQ_HINT_RE = re.compile(
    r"(?:headquartered|based|founded)\s+in\s+([A-Z][A-Za-z\s,.]+?)(?:[.,]|\s+in\s+\d{4}|$)")
ORGANISATION_RE = re.compile(
    r"\b(compan(y|ies)|corporation|conglomerate|startup|firm|bank|platform|software|website|marketplace|retailer|"
    r"store|chain|brand|editor|developer|publisher|provider|exchange|service|nonprofit|non-profit|charit\w+|foundation|"
    r"humanitarian organization)\b", re.I)

ANNUAL_REPORT_FORMS = {"10-K", "20-F", "40-F"}  # domestic / foreign private issuer / Canadian
REVENUE_TAGS = {
    "us-gaap": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet"],
    "ifrs-full": ["Revenue"],  # foreign issuers on a 20-F often report only under IFRS
}
MAX_REVENUE_AGE_DAYS = 730


def is_about_an_organisation(summary: dict) -> bool:
    """Reads the short description, or the first sentence when there is none."""
    text = summary.get("description") or (summary.get("extract") or "").split(". ")[0]
    return bool(ORGANISATION_RE.search(text))


# ---------------------------------------------------------------------------
# Source 1: company site scrape
# ---------------------------------------------------------------------------
def scrape_company_site(domain: str) -> dict:
    for scheme in ("https://", "https://www."):
        url = f"{scheme}{domain}"
        try:
            resp = requests.get(url, headers={"User-Agent": SITE_USER_AGENT},
                               timeout=SITE_TIMEOUT, allow_redirects=True)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            title = soup.title.string.strip() if soup.title and soup.title.string else None
            meta = soup.find("meta", attrs={"name": "description"})
            description = meta.get("content", "").strip() if meta else None
            has_careers = bool(CAREERS_HINTS.search(resp.text[:50000]))  # cap scan for speed
            return dict(site_title=title, site_description=description,
                       has_careers_page=has_careers, site_ok=True)
        except requests.exceptions.RequestException:
            continue
    return dict(site_title=None, site_description=None, has_careers_page=None, site_ok=False)


# ---------------------------------------------------------------------------
# Source 2: Wikipedia summary (free "web search" stand-in)
# ---------------------------------------------------------------------------
def fetch_wikipedia_summary(company_name: str) -> dict:
    title_variants = [company_name, f"{company_name} (company)", f"{company_name}, Inc."]
    for title in title_variants:
        url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{title.replace(' ', '_')}"
        try:
            resp = requests.get(url, headers={"User-Agent": SITE_USER_AGENT}, timeout=WIKI_TIMEOUT)
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            data = resp.json()
            if data.get("type") == "disambiguation" or not is_about_an_organisation(data):
                continue
            extract = data.get("extract", "")
            hq_match = HQ_HINT_RE.search(extract)
            return dict(wiki_description=data.get("description"), wiki_extract=extract,
                       wiki_hq_guess=hq_match.group(1).strip() if hq_match else None, wiki_ok=True)
        except requests.exceptions.RequestException:
            continue
    return dict(wiki_description=None, wiki_extract=None, wiki_hq_guess=None, wiki_ok=False)


# ---------------------------------------------------------------------------
# Source 3: SEC EDGAR (public companies only)
# ---------------------------------------------------------------------------
SEC_SUFFIX_RE = re.compile(
    r",?\s+(Inc\.?|Incorporated|Corp\.?|Corporation|Co\.?|Company|Ltd\.?|LLC|L\.P\.|PLC|"
    r"Holdings?|Group|S\.A\.?|N\.V\.?|A\.?G\.?|S\.?E\.?|ASA|SpA|B\.?V\.?)\.?\s*$", re.IGNORECASE)
# SEC appends the state of incorporation in slashes to disambiguate same-named companies,
# e.g. "WHIRLPOOL CORP /DE/" — strip this before/between suffix-stripping passes.
STATE_CODE_RE = re.compile(r"\s*/[A-Z]{2}/\s*$")

# Names no rule can connect to the right filer, by CIK. "Unity" alone matches a bank, and
# "Honeywell" matches its aerospace spin-off.
SEC_CIK_OVERRIDES = {"john deere": "0000315189", "unity": "0001810806", "honeywell": "0000773840",
                     "robinhood": "0001783879", "instacart": "0001579091", "bill.com": "0001786352"}


def normalize_sec_name(name: str) -> str:
    """Strip trailing corporate suffixes and state-of-incorporation codes so
    'Asana, Inc.' and 'WHIRLPOOL CORP /DE/' compare equal to 'Asana' and 'Whirlpool'.
    Iterative because some names stack them ('X Holdings, Inc. /DE/')."""
    prev, n = None, name.strip()
    while prev != n:
        prev = n
        n = STATE_CODE_RE.sub("", n)
        n = SEC_SUFFIX_RE.sub("", n).strip()
    return n.lower()


def load_ticker_map() -> dict:
    """Downloads (once, cached to disk) the full CIK/ticker/name mapping.
    Returns {normalized_name: cik_str} — keyed by suffix-stripped name so 'Asana'
    (our seed data) matches 'Asana, Inc.' (SEC's official title)."""
    if TICKER_CACHE.exists():
        raw = json.loads(TICKER_CACHE.read_text(encoding="utf-8"))
    else:
        resp = requests.get("https://www.sec.gov/files/company_tickers.json",
                            headers={"User-Agent": SEC_USER_AGENT}, timeout=SEC_TIMEOUT)
        resp.raise_for_status()
        raw = resp.json()
        TICKER_CACHE.write_text(json.dumps(raw), encoding="utf-8")
    name_to_cik = {}
    for entry in raw.values():
        cik = str(entry["cik_str"]).zfill(10)
        name_to_cik[normalize_sec_name(entry["title"])] = cik
    return name_to_cik


def find_cik(company_name: str, ticker_map: dict) -> str | None:
    """The filer's id, or None. Two candidates count as no answer: wrong revenue is worse than none."""
    query = normalize_sec_name(company_name)
    if query in SEC_CIK_OVERRIDES:
        return SEC_CIK_OVERRIDES[query]
    if query in ticker_map:
        return ticker_map[query]

    def squeeze(name):  # "Kohl's" and "KOHLS Corp", "The Trade Desk" and "Trade Desk, Inc."
        return re.sub(r"[^a-z0-9]", "", re.sub(r"^the ", "", name))
    same = {cik for name, cik in ticker_map.items() if squeeze(name) == squeeze(query)}
    longer = {cik for name, cik in ticker_map.items() if len(query) >= 4 and name.startswith(query + " ")}
    found = same or longer  # "Robinhood" and "Robinhood Markets"
    return found.pop() if len(found) == 1 else None


def latest_annual_revenue(facts: dict, today: date | None = None) -> dict | None:
    """The newest full-year figure across every revenue tag.

    Companies change tags over the years, so the first tag with data is often years old.
    A 10-K also lists quarters, so the period must be about a year long."""
    newest = None
    for taxonomy, tags in REVENUE_TAGS.items():
        for tag in tags:
            for e in facts.get(taxonomy, {}).get(tag, {}).get("units", {}).get("USD", []):
                if e.get("form") not in ANNUAL_REPORT_FORMS or not e.get("start"):
                    continue
                end = date.fromisoformat(e["end"])
                if 350 <= (end - date.fromisoformat(e["start"])).days <= 380:
                    rank = (end, e.get("filed", ""), e["val"])
                    if newest is None or rank > newest[0]:
                        newest = (rank, e)
    if newest is None or ((today or date.today()) - newest[0][0]).days > MAX_REVENUE_AGE_DAYS:
        return None
    return newest[1]


def fetch_sec_revenue(cik: str) -> dict:
    empty = dict(sec_cik=cik, sec_revenue_usd=None, sec_revenue_fy=None, sec_revenue_form=None)
    try:
        resp = requests.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json",
                            headers={"User-Agent": SEC_USER_AGENT}, timeout=SEC_TIMEOUT)
        resp.raise_for_status()
    except requests.exceptions.RequestException:
        return empty | {"sec_ok": False}
    latest = latest_annual_revenue(resp.json().get("facts", {}))
    if not latest:
        return empty | {"sec_ok": True}
    return dict(sec_cik=cik, sec_revenue_usd=latest["val"], sec_revenue_fy=f"ending {latest['end']}",
                sec_revenue_form=latest["form"], sec_ok=True)


# ---------------------------------------------------------------------------
def init_db():
    conn = sqlite3.connect(paths.DB)
    conn.execute("""CREATE TABLE IF NOT EXISTS enrichments (
        domain TEXT PRIMARY KEY, company_name TEXT,
        site_title TEXT, site_description TEXT, has_careers_page INTEGER, site_ok INTEGER,
        wiki_description TEXT, wiki_extract TEXT, wiki_hq_guess TEXT, wiki_ok INTEGER,
        sec_cik TEXT, sec_revenue_usd INTEGER, sec_revenue_fy TEXT, sec_revenue_form TEXT, sec_ok INTEGER,
        fetched_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    # Migration: CREATE TABLE IF NOT EXISTS only creates the table on a fresh DB — it
    # does NOT add new columns to a table that already exists from an earlier version
    # of this script (e.g. enrichment.db was created before sec_revenue_form existed).
    # Since this file is shared with match_company.py's cache tables, deleting it to
    # "fix" a schema mismatch would also wipe unrelated cached data — so migrate instead.
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(enrichments)")}
    if "sec_revenue_form" not in existing_cols:
        conn.execute("ALTER TABLE enrichments ADD COLUMN sec_revenue_form TEXT")
        print("Migrated enrichments table: added sec_revenue_form column.")
    conn.commit()
    return conn


def enrich_company(row: dict, ticker_map: dict) -> dict:
    result = {"domain": row["domain"], "company_name": row["company_name"]}
    result.update(scrape_company_site(row["domain"]))
    result.update(fetch_wikipedia_summary(row["company_name"]))
    if row["funding_stage"] == "public":
        cik = find_cik(row["company_name"], ticker_map)
        if cik:
            time.sleep(SEC_RATE_LIMIT_DELAY)
            result.update(fetch_sec_revenue(cik))
        else:
            result.update(dict(sec_cik=None, sec_revenue_usd=None, sec_revenue_fy=None,
                              sec_revenue_form=None, sec_ok=False))
    else:
        result.update(dict(sec_cik=None, sec_revenue_usd=None, sec_revenue_fy=None,
                          sec_revenue_form=None, sec_ok=None))
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="re-fetch even if cached")
    ap.add_argument("--limit", type=int, default=None, help="only process first N companies")
    args = ap.parse_args()

    companies = paths.read_csv(paths.SEED)
    if args.limit:
        companies = companies[: args.limit]

    db = init_db()
    cached_domains = set()
    if not args.refresh:
        # Only skip domains that had at least one successful fetch — a fully-failed
        # attempt (e.g. a transient network blip) should retry automatically on the
        # next run, not require --refresh. Caching should save real work, not lock in
        # a bad first attempt.
        cached_domains = {r[0] for r in db.execute(
            "SELECT domain FROM enrichments WHERE site_ok=1 OR wiki_ok=1 OR sec_ok=1")}

    ticker_map = None  # lazy-load only if we actually hit a public company
    stats = {"site_ok": 0, "wiki_ok": 0, "sec_ok": 0, "sec_attempted": 0, "cached_skipped": 0}

    for i, row in enumerate(companies, 1):
        if row["domain"] in cached_domains:
            stats["cached_skipped"] += 1
            continue
        if row["funding_stage"] == "public" and ticker_map is None:
            print("Downloading SEC ticker map (one-time, cached to disk)...")
            try:
                ticker_map = load_ticker_map()
            except requests.exceptions.RequestException as e:
                print(f"  [SEC ticker map unavailable ({e}) — continuing without SEC revenue "
                     f"data this run. Check SEC_USER_AGENT is set to your real contact info.]")
                ticker_map = {}  # sentinel "tried and failed" — distinct from None ("haven't
                                 # tried yet") so we don't re-attempt the download every company

        print(f"[{i}/{len(companies)}] {row['company_name']} ({row['domain']})...")
        try:
            r = enrich_company(row, ticker_map or {})
        except Exception as e:
            print(f"  [unexpected error enriching {row['company_name']}: {e} — skipping, "
                 f"will retry next run since nothing was cached for it]")
            continue
        stats["site_ok"] += bool(r.get("site_ok"))
        stats["wiki_ok"] += bool(r.get("wiki_ok"))
        if row["funding_stage"] == "public":
            stats["sec_attempted"] += 1
            stats["sec_ok"] += bool(r.get("sec_ok") and r.get("sec_revenue_usd"))

        db.execute("""INSERT OR REPLACE INTO enrichments
            (domain, company_name, site_title, site_description, has_careers_page, site_ok,
             wiki_description, wiki_extract, wiki_hq_guess, wiki_ok,
             sec_cik, sec_revenue_usd, sec_revenue_fy, sec_revenue_form, sec_ok)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (r["domain"], r["company_name"], r.get("site_title"), r.get("site_description"),
            r.get("has_careers_page"), r.get("site_ok"), r.get("wiki_description"),
            r.get("wiki_extract"), r.get("wiki_hq_guess"), r.get("wiki_ok"),
            r.get("sec_cik"), r.get("sec_revenue_usd"), r.get("sec_revenue_fy"),
            r.get("sec_revenue_form"), r.get("sec_ok")))
        db.commit()

    print(f"\nDone. {stats['cached_skipped']} already cached (skipped), "
         f"{len(companies) - stats['cached_skipped']} freshly fetched.")
    attempted = len(companies) - stats["cached_skipped"]
    if attempted:
        print(f"  Site scrape success:  {stats['site_ok']}/{attempted}")
        print(f"  Wikipedia found:      {stats['wiki_ok']}/{attempted}")
        if stats["sec_attempted"]:
            print(f"  SEC revenue found:    {stats['sec_ok']}/{stats['sec_attempted']} "
                 f"(of {stats['sec_attempted']} public companies)")
    print(f"\nCached in {paths.DB}, table `enrichments`. Re-run anytime — already-cached "
         f"domains are skipped automatically. Use --refresh to force re-fetching.")


if __name__ == "__main__":
    main()
