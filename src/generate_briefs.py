"""
generate_briefs.py — Phase 4: triage briefs for P1/P2 leads only.

Grounding discipline (strategy doc §3): "grounded ONLY in enrichment-table facts."
The prompt lists every fact we actually have and explicitly forbids the model from
using outside knowledge about the company, even if it recognizes the name — this
matters because an LLM asked to write about "Stripe" will happily fabricate
plausible-sounding details from training data if not told not to. If a fact is
missing (no enrichment data, company not in companies_seed), the brief must say
"not available," never guess.

RAG surface (per architecture doc, "small but genuine"): rather than real vector
embeddings — overkill for 147 companies and untestable in this sandbox — similar-
account retrieval uses structured similarity (same industry tier + employee band +
funding bucket) computed in SQL. Deterministic, cheap, auditable: the same
"deterministic where possible" thesis applied to retrieval, not just scoring.

Usage: python src/generate_briefs.py
"""

import csv
import json
import sqlite3
from pathlib import Path

from llm_backends import call_llm, backend_status_message

ROOT = Path(__file__).resolve().parent.parent
DB_FILE = ROOT / "data" / "enrichment.db"
OUT_CSV = ROOT / "data" / "triage_briefs.csv"
OUT_MD = ROOT / "data" / "triage_briefs.md"

REQUIRED_KEYS = {"why_it_matters", "first_touch", "open_questions"}


def init_db(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS triage_briefs (
        lead_id TEXT PRIMARY KEY, why_it_matters TEXT, first_touch TEXT,
        open_questions TEXT, fetched_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    conn.commit()


def employee_band(n):
    if n is None:
        return None
    if 100 <= n <= 1000:
        return "sweet_spot"
    if 50 <= n <= 5000:
        return "sellable"
    if n < 25:
        return "below_floor"
    return "above_ceiling"


def funding_bucket(stage):
    if stage in ("series_b", "series_c", "series_d_plus", "public", "pe_backed"):
        return "positive"
    if stage in ("series_a", "bootstrapped_established"):
        return "neutral"
    if stage in ("pre_seed", "seed"):
        return "negative"
    return None


def find_similar_accounts(conn, lead_id, industry_tier, employees, funding_stage):
    """Structured-similarity retrieval: other P1/P2 leads at companies sharing
    industry tier + employee band + funding bucket. Deterministic, no embeddings."""
    band = employee_band(employees)
    bucket = funding_bucket(funding_stage)
    if band is None or bucket is None:
        return None
    rows = conn.execute("""
        SELECT s.final_tier, c.industry, c.employee_count_est
        FROM v_final_routing s
        JOIN company_matches cm ON s.lead_id = cm.lead_id
        JOIN companies c ON cm.matched_company = c.company_name
        WHERE s.lead_id != ? AND s.final_tier IN ('P1','P2')
          AND c.industry_tier = ?
          AND c.funding_stage IN (
              SELECT funding_stage FROM companies WHERE (
                  CASE WHEN funding_stage IN ('series_b','series_c','series_d_plus','public','pe_backed') THEN 'positive'
                       WHEN funding_stage IN ('series_a','bootstrapped_established') THEN 'neutral'
                       WHEN funding_stage IN ('pre_seed','seed') THEN 'negative' END
              ) = ?
          )
    """, (lead_id, industry_tier, bucket)).fetchall()
    # Employee band is derived (not a stored column), so filter in Python — this was
    # previously computed but never applied, which let unrelated companies (different
    # industries entirely) count as "similar" purely on funding-stage overlap.
    rows = [(tier, industry) for tier, industry, emp in rows if employee_band(emp) == band]
    if not rows:
        return None
    total = len(rows)
    p1_count = sum(1 for tier, _ in rows if tier == "P1")
    industries = {ind for _, ind in rows}
    industry_note = industries.pop() if len(industries) == 1 else "this space"
    return (f"Resembles {total} other {'lead' if total == 1 else 'leads'} in {industry_note} "
           f"currently P1/P2 in the pipeline, {p1_count} of which scored P1.")


def gather_facts(conn, lead_id):
    lead = conn.execute("SELECT title, message FROM leads WHERE lead_id = ?", (lead_id,)).fetchone()
    scored = conn.execute(
        "SELECT matched_company, score, final_tier FROM v_final_routing WHERE lead_id = ?",
        (lead_id,)).fetchone()
    title, message = lead
    company, score, tier = scored

    comp = conn.execute(
        "SELECT industry_tier, employee_count_est, geography, funding_stage FROM companies WHERE company_name = ?",
        (company,)).fetchone()
    industry_tier = employees = geography = funding_stage = None
    if comp:
        industry_tier, employees, geography, funding_stage = comp

    enrichment = None
    has_enrichment_table = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='enrichments'").fetchone()
    if has_enrichment_table and comp:
        domain = conn.execute("SELECT domain FROM companies WHERE company_name = ?", (company,)).fetchone()
        if domain:
            enrichment = conn.execute(
                "SELECT site_description, wiki_extract, wiki_hq_guess, sec_revenue_usd, sec_revenue_fy "
                "FROM enrichments WHERE domain = ?", (domain[0],)).fetchone()

    similar = find_similar_accounts(conn, lead_id, industry_tier, employees, funding_stage)

    return dict(
        company=company, title=title, message=message, score=score, tier=tier,
        site_description=enrichment[0] if enrichment else None,
        wiki_extract=enrichment[1] if enrichment else None,
        wiki_hq_guess=enrichment[2] if enrichment else None,
        sec_revenue_usd=enrichment[3] if enrichment else None,
        sec_revenue_fy=enrichment[4] if enrichment else None,
        similar_accounts=similar,
    )


def build_brief_prompt(facts: dict) -> str:
    def fact_or_na(v):
        return v if v else "not available"

    revenue_line = (f"${facts['sec_revenue_usd']:,} (FY{facts['sec_revenue_fy']}, from SEC filing)"
                    if facts["sec_revenue_usd"] else "not available")

    return (
        "You are writing an internal sales triage brief. Use ONLY the facts listed below. "
        "Do NOT use any outside knowledge about this company, even if you recognize the name — "
        "if you know something about them that isn't listed here, do not include it. "
        "If a fact says 'not available', say so in the brief rather than guessing or inferring.\n\n"
        f"FACTS:\n"
        f"- Company (as matched by our pipeline): {facts['company']}\n"
        f"- Contact's title: {facts['title']}\n"
        f"- Contact's message: {facts['message']!r}\n"
        f"- Lead score: {facts['score']}/100, tier: {facts['tier']}\n"
        f"- What the company does (from their website): {fact_or_na(facts['site_description'])}\n"
        f"- Wikipedia summary: {fact_or_na(facts['wiki_extract'])}\n"
        f"- HQ (best guess): {fact_or_na(facts['wiki_hq_guess'])}\n"
        f"- Public company revenue: {revenue_line}\n"
        f"- Pipeline context: {fact_or_na(facts['similar_accounts'])}\n\n"
        "Write:\n"
        "1. why_it_matters: EXACTLY 5 sentences on why this lead deserves attention, "
        "grounded only in the facts above\n"
        "2. first_touch: one specific suggested opening move for outreach\n"
        "3. open_questions: 2-3 questions the rep should ask to qualify further\n\n"
        'Respond ONLY with JSON: {"why_it_matters": "...", "first_touch": "...", '
        '"open_questions": ["...", "..."]}'
    )


def generate_brief(lead_id: str, conn) -> dict | None:
    import llm_backends
    cache_key = f"{llm_backends.LLM_BACKEND}:{lead_id}"
    cached = conn.execute("SELECT why_it_matters, first_touch, open_questions FROM triage_briefs "
                          "WHERE lead_id = ?", (cache_key,)).fetchone()
    if cached:
        return dict(why_it_matters=cached[0], first_touch=cached[1], open_questions=json.loads(cached[2]))

    facts = gather_facts(conn, lead_id)
    prompt = build_brief_prompt(facts)
    parsed = call_llm(prompt)
    if parsed is None or not REQUIRED_KEYS.issubset(parsed.keys()):
        return None  # LLM unreachable or malformed output -> caller skips this lead

    conn.execute("INSERT OR REPLACE INTO triage_briefs (lead_id, why_it_matters, first_touch, open_questions) "
                "VALUES (?,?,?,?)",
                (cache_key, parsed["why_it_matters"], parsed["first_touch"],
                 json.dumps(parsed["open_questions"])))
    conn.commit()
    return parsed


def main():
    conn = sqlite3.connect(DB_FILE)
    init_db(conn)
    print(backend_status_message() + "\n")

    p1p2 = [r[0] for r in conn.execute(
        "SELECT lead_id FROM v_final_routing WHERE final_tier IN ('P1','P2') ORDER BY score DESC")]
    print(f"{len(p1p2)} P1/P2 leads to brief\n")

    results, skipped = [], 0
    for lead_id in p1p2:
        brief = generate_brief(lead_id, conn)
        if brief is None:
            skipped += 1
            continue
        facts = gather_facts(conn, lead_id)
        results.append(dict(lead_id=lead_id, company=facts["company"], tier=facts["tier"],
                           score=facts["score"], **brief))

    with open(OUT_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["lead_id", "company", "tier", "score", "why_it_matters", "first_touch", "open_questions"])
        for r in results:
            w.writerow([r["lead_id"], r["company"], r["tier"], r["score"], r["why_it_matters"],
                       r["first_touch"], " | ".join(r["open_questions"])])

    with open(OUT_MD, "w", encoding="utf-8") as f:
        f.write("# Triage Briefs\n\n")
        for r in results:
            f.write(f"## {r['lead_id']} — {r['company']} ({r['tier']}, score {r['score']})\n\n")
            f.write(f"**Why it matters:** {r['why_it_matters']}\n\n")
            f.write(f"**Suggested first touch:** {r['first_touch']}\n\n")
            f.write("**Open questions:**\n")
            for q in r["open_questions"]:
                f.write(f"- {q}\n")
            f.write("\n---\n\n")

    print(f"Generated {len(results)} briefs -> {OUT_CSV}, {OUT_MD}")
    if skipped:
        print(f"Skipped {skipped} leads (LLM backend unreachable or returned malformed output)")


if __name__ == "__main__":
    main()
