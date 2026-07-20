"""
enrich_companies.py — Phase 2, part 2: enrich each unique real company with public,
free data (per strategy doc §2.2 — no Clearbit/ZoomInfo, enrichment is web-based).

Three sources, in order of reliability:
  1. Company site scrape: homepage <title> + meta description ("what they do"),
     plus a naive careers-page detector.
  2. Wikipedia REST summary API: HQ/description best-effort, free, no key, no rate
     limit worth worrying about. Used as the free stand-in for "web search" — real
     search APIs (Google/Bing) all require signup even on their free tiers, and
     scraping a search engine's results page is fragile and ToS-gray-area, so
     Wikipedia is the more honest free option for well-known companies. Swap in
     Google Custom Search (100 free queries/day) or Bing if you need long-tail
     coverage beyond notable companies.
  3. SEC EDGAR XBRL company facts: real revenue figures for public companies only
     (funding_stage == "public" in our seed data). Free, official, no key — but
     requires a descriptive User-Agent per SEC policy (see SEC_USER_AGENT below;
     edit it to your own name/email before running for real, or SEC may 403 you).

Caching: every result is written to the `enrichments` table in data/enrichment.db,
keyed by domain, so re-runs only fetch companies not already cached. Use --refresh
to force re-fetching everything.

IMPORTANT: this script needs real internet access to arbitrary domains (company
homepages, en.wikipedia.org, data.sec.gov). It will not work from a sandboxed
environment with a restricted network allowlist — run it on your own machine.

Usage: python src/enrich_companies.py [--refresh] [--limit N]
"""

import argparse
import csv
import difflib
import json
import re
import sqlite3
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
SEED_FILE = ROOT / "data" / "companies_seed.csv"
DB_FILE = ROOT / "data" / "enrichment.db"
TICKER_CACHE = ROOT / "data" / "sec_company_tickers.json"

# SEC requires a descriptive User-Agent identifying you, or it will 403 you.
# Edit this before running for real: https://www.sec.gov/os/webmaster-faq#developers
SEC_USER_AGENT = "LeadTriageAgent research-project contact@example.com"
SITE_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LeadTriageAgent/1.0"

SEC_RATE_LIMIT_DELAY = 0.15  # SEC allows 10 req/s; stay comfortably under it
SITE_TIMEOUT = 10
WIKI_TIMEOUT = 10
SEC_TIMEOUT = 15

CAREERS_HINTS = re.compile(r"career|jobs|join.?us|we.?re.?hiring", re.IGNORECASE)
HQ_HINT_RE = re.compile(
    r"(?:headquartered|based|founded)\s+in\s+([A-Z][A-Za-z\s,.]+?)(?:[.,]|\s+in\s+\d{4}|$)")

ANNUAL_REPORT_FORMS = {"10-K", "20-F", "40-F"}  # domestic / foreign-private-issuer / Canadian MJDS
REVENUE_TAGS = ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"]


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
            if data.get("type") == "disambiguation":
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

# A handful of companies whose SEC legal name shares no meaningful substring with the
# brand name at all — no string-similarity approach bridges "John Deere" to "DEERE & CO"
# or "Instacart" to "Maplebear Inc." (its actual registrant name). Confirmed via direct
# lookup against SEC's ticker file (2026-07-19); add more here as you find them rather
# than trying to make the fuzzy matcher smarter — some of these are fundamentally
# unmatchable without a lookup table.
SEC_NAME_ALIASES = {
    "john deere": "deere",  # -> normalize_sec_name("DEERE & CO") == "deere"
}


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
    query = normalize_sec_name(company_name)
    query = SEC_NAME_ALIASES.get(query, query)
    if query in ticker_map:
        return ticker_map[query]
    # Containment fallback: "robinhood" vs SEC's "Robinhood Markets" — "Markets" is a
    # real brand word, not a legal suffix, so it survives normalization and a pure
    # similarity ratio undershoots any reasonable cutoff for short names. But if our
    # query is a clean prefix of a candidate (or vice versa), that's a strong signal
    # regardless of the extra trailing word. Prefer the shortest such match (least
    # extra text = most likely the right entity, not a coincidental prefix collision).
    prefix_matches = [k for k in ticker_map if len(query) >= 4 and
                      (k.startswith(query + " ") or query.startswith(k + " ") or k == query)]
    if prefix_matches:
        best = min(prefix_matches, key=len)
        return ticker_map[best]
    # fuzzy fallback on already-normalized names for everything else (typos, minor variants)
    matches = difflib.get_close_matches(query, ticker_map.keys(), n=1, cutoff=0.80)
    return ticker_map[matches[0]] if matches else None


IFRS_REVENUE_TAGS = ["Revenue"]  # IFRS standard concept name (IAS 1 / IFRS 15), singular —
                                 # distinct from us-gaap's plural "Revenues". Foreign private
                                 # issuers filing 20-F often report under ifrs-full instead of
                                 # reconciling to US-GAAP, so us-gaap-only lookups miss them
                                 # entirely (confirmed via Grab Holdings, which has zero
                                 # us-gaap revenue tags but presumably reports IFRS revenue).


def _best_annual_entry(entries: list) -> dict | None:
    """Prefer fp=='FY' entries, but fall back to any entry under an accepted annual
    form — the form type (10-K/20-F/40-F) already guarantees it's annual data, and
    some companies' XBRL tagging doesn't consistently set fp='FY' even on annual
    filings (confirmed via Amazon, where fp=='FY' filtering alone found nothing
    despite the revenue tag being present)."""
    annual_strict = [e for e in entries if e.get("form") in ANNUAL_REPORT_FORMS and e.get("fp") == "FY"]
    pool = annual_strict or [e for e in entries if e.get("form") in ANNUAL_REPORT_FORMS]
    return max(pool, key=lambda e: e.get("end", "")) if pool else None


def fetch_sec_revenue(cik: str) -> dict:
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
    try:
        resp = requests.get(url, headers={"User-Agent": SEC_USER_AGENT}, timeout=SEC_TIMEOUT)
        resp.raise_for_status()
        all_facts = resp.json().get("facts", {})

        for taxonomy, tags in [("us-gaap", REVENUE_TAGS), ("ifrs-full", IFRS_REVENUE_TAGS)]:
            facts = all_facts.get(taxonomy, {})
            for tag in tags:
                entries = facts.get(tag, {}).get("units", {}).get("USD", [])
                latest = _best_annual_entry(entries)
                if latest:
                    return dict(sec_cik=cik, sec_revenue_usd=latest["val"],
                               sec_revenue_fy=latest.get("fy"), sec_revenue_form=latest.get("form"),
                               sec_ok=True)
        return dict(sec_cik=cik, sec_revenue_usd=None, sec_revenue_fy=None, sec_revenue_form=None, sec_ok=True)
    except requests.exceptions.RequestException:
        return dict(sec_cik=cik, sec_revenue_usd=None, sec_revenue_fy=None, sec_revenue_form=None, sec_ok=False)


# ---------------------------------------------------------------------------
def init_db():
    conn = sqlite3.connect(DB_FILE)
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

    companies = list(csv.DictReader(open(SEED_FILE, newline="", encoding="utf-8")))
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
    print(f"\nCached in {DB_FILE}, table `enrichments`. Re-run anytime — already-cached "
         f"domains are skipped automatically. Use --refresh to force re-fetching.")


if __name__ == "__main__":
    main()
