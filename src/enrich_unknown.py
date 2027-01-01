"""Looks up companies nobody has on file, for leads that would matter if the company fits.

A work email from an unknown domain used to mean "a person has to look". Here the dossier
agent identifies the company and returns only the facts it could prove: size, country,
funding, industry, whether it competes with us. The next match and score run uses them.

It costs real money per company, so it is opt-in, capped, and skips any lead that could not
reach P1 or P2 even at a perfect company. Every answer is kept, including "could not tell",
so nobody pays twice. Facts older than 180 days are looked up again.

    python src/enrich_unknown.py --limit 3 --budget 1.00
"""

import argparse
import json
import sqlite3
from contextlib import closing

import dossier_link
import icp
import paths
from match_company import domain_of, is_personal

MAX_AGE_DAYS = 180


def open_store() -> sqlite3.Connection:
    store = sqlite3.connect(paths.LIVE_DB)
    store.execute("CREATE TABLE IF NOT EXISTS live_companies (domain TEXT PRIMARY KEY, company TEXT, evidence TEXT, "
                      "cost_usd REAL, fetched_at TEXT DEFAULT CURRENT_TIMESTAMP)")
    store.execute(f"DELETE FROM live_companies WHERE fetched_at < datetime('now', '-{MAX_AGE_DAYS} days')")
    store.commit()
    return store


def candidates(db, store) -> list[dict]:
    """One entry per unknown domain, best lead first."""
    best_firmographics = sum(db.execute(
        "SELECT MAX(points) FROM scoring_weights WHERE feature = ?", (f,)).fetchone()[0]
        for f in ("industry", "employee_band", "revenue_funding", "geography"))
    p2 = db.execute("SELECT value FROM thresholds WHERE name = 'p2_score'").fetchone()[0]
    known = {r[0] for r in store.execute("SELECT domain FROM live_companies")}
    found: dict[str, dict] = {}
    for lead_id, email, company, country, points, score in db.execute("""
            SELECT l.lead_id, l.email, l.company, l.country, f.persona_pts + f.intent_pts, r.score
            FROM v_final_routing r JOIN leads l USING (lead_id) JOIN v_feature_scores f USING (lead_id)
            WHERE r.match_method = 'unknown_domain' AND r.final_tier = 'HUMAN_REVIEW'
              AND r.dq_reason <> 'possible_injection' AND r.intent IN ('active_evaluation', 'pricing_inquiry')
            ORDER BY r.score DESC, l.lead_id"""):
        domain = domain_of(email)
        if points + best_firmographics >= p2 and domain not in known and not is_personal(domain):
            found.setdefault(domain, {"domain": domain, "lead_id": lead_id, "score": score,
                                      "company": company, "country": country})
    return list(found.values())


def as_company(result: dict | None) -> dict | None:
    """The dossier agent's proven facts as a row of companies_seed.csv. Unproven fields stay empty.

    None unless the industry and either size or funding were proven. With less than that the
    score would rest on the lead's own word, and a good job title alone could reach P1."""
    if not result or not result["profile"].get("industry") or not (
            result["profile"].get("employees") or result["profile"].get("funding_stage")):
        return None
    from dossier_agent.profile import employee_estimate
    p = result["profile"]
    industry = p.get("industry")
    return {
        "company_name": result["company"], "domain": result["domain"], "industry": industry,
        "industry_tier": icp.industry_tier(industry) if industry else None,
        "employee_count_est": employee_estimate(p.get("employees")), "geography": p.get("hq_country"),
        "funding_stage": p.get("funding_stage"),
        # Our reading of a website is not proof, so a competitor found this way goes to a person.
        "is_competitor": "SUSPECTED" if p.get("competes_with_us") == "yes" else "FALSE",
        "notes": "looked up live",
    }


def enrich(db, store, limit: int, budget: dossier_link.Budget) -> int:
    """Returns how many companies can now be scored."""
    agent, identified = dossier_link.pipeline(), 0
    for c in candidates(db, store)[:limit]:
        before = budget.spent
        try:
            with budget.metered():
                result = agent.profile_company(
                    c["domain"], dossier_link.one_line(c["company"]) or None,
                    context=f"Someone there wrote to us from {dossier_link.one_line(c['country'])}.",
                    budget_usd=budget.remaining())
        except Exception as e:  # out of budget, network, refusal: nothing is stored, so it can be tried again
            print(f"  {c['domain']}: lookup failed, a person still has to look ({type(e).__name__}: {e})")
            continue
        company = as_company(result)
        store.execute("INSERT OR REPLACE INTO live_companies (domain, company, evidence, cost_usd) VALUES (?, ?, ?, ?)",
                      (c["domain"], json.dumps(company) if company else None,
                       json.dumps(result["evidence"]) if result else None, budget.spent - before))
        store.commit()
        identified += bool(company)
        facts = {k: v for k, v in (company or {}).items() if v and k not in ("notes", "domain", "industry_tier")}
        print(f"  {c['domain']}: {facts or 'too little could be proven, a person still has to look'}")
    return identified


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, default=3, help="most companies to look up (default 3)")
    ap.add_argument("--budget", type=float, default=1.00, help="most to spend, in dollars (default 1.00)")
    args = ap.parse_args()
    with closing(sqlite3.connect(paths.DB)) as db, closing(open_store()) as store:
        print(f"{len(candidates(db, store))} unknown companies worth looking up, doing at most {args.limit}")
        budget = dossier_link.Budget(args.budget)
        identified = enrich(db, store, args.limit, budget)
    print(f"{identified} can now be scored, spent ${budget.spent:.2f}")


if __name__ == "__main__":
    main()
