"""One-off diagnostic: why did these specific public companies fail SEC matching?
Uses the already-cached ticker file (no new network calls) for part 1, and fetches
Amazon + Grab's real companyfacts JSON for part 2. Run once, paste the output back.
"""
import json
import requests
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TICKER_CACHE = ROOT / "data" / "sec_company_tickers.json"
SEC_USER_AGENT = "LeadTriageAgent research-project contact@example.com"  # match your real one

MISSING_NO_CIK = ["Instacart", "Poshmark", "Grubhub", "Criteo", "Robinhood", "Coinbase",
                 "Hims & Hers", "Teladoc", "Udemy", "WeWork", "John Deere", "Whirlpool",
                 "Honeywell", "Nordstrom", "Big Lots", "Bill.com", "AvidXchange",
                 "Nubank", "Zomato", "Sage"]

print("=" * 70)
print("PART 1: what does SEC actually call these companies?")
print("=" * 70)
raw = json.loads(TICKER_CACHE.read_text(encoding="utf-8"))
all_titles = [(entry["title"], entry["cik_str"]) for entry in raw.values()]

for name in MISSING_NO_CIK:
    query_words = set(name.lower().replace("&", "").split())
    # find any SEC title that shares a significant word with our query name
    candidates = [(title, cik) for title, cik in all_titles
                 if query_words & set(title.lower().replace(",", "").replace(".", "").split())]
    if candidates:
        shown = candidates[:3]
        print(f"{name!r}: {len(candidates)} partial match(es), e.g. {shown}")
    else:
        print(f"{name!r}: NO partial match found anywhere in SEC's ticker file "
             f"(likely genuinely not SEC-registered, or delisted)")

print()
print("=" * 70)
print("PART 2: what revenue tags does Amazon actually report under?")
print("=" * 70)
for name, cik in [("Amazon", "0001018724"), ("Grab Holdings", "0001855612")]:
    try:
        resp = requests.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json",
                           headers={"User-Agent": SEC_USER_AGENT}, timeout=15)
        resp.raise_for_status()
        facts = resp.json().get("facts", {}).get("us-gaap", {})
        revenue_like_tags = [k for k in facts if "revenue" in k.lower() or "sales" in k.lower()]
        print(f"\n{name} (CIK {cik}) — revenue-like tags found: {revenue_like_tags}")
        for tag in revenue_like_tags[:3]:
            entries = facts[tag].get("units", {}).get("USD", [])
            annual_like = [e for e in entries if e.get("fp") == "FY"][:2]
            print(f"  {tag}: {len(entries)} total entries, sample fp='FY' entries: {annual_like}")
    except Exception as e:
        print(f"{name}: fetch failed — {e}")
