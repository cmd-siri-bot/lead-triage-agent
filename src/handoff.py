"""The join: top leads go to the account dossier agent and come back with a cited dossier
and a reply, queued for a person to approve.

One dossier per company however many people wrote in, one reply per lead. Highest score
first, until --limit companies or --budget dollars. A lead already in the queue is never
done twice. The reply answers what the lead wrote; it is checked against their message and
the dossier by the dossier agent's own rules, and nothing is sent.

    python src/handoff.py --limit 3 --budget 1.50
"""

import argparse
import hashlib
import json
import logging
import os
import sqlite3
from contextlib import closing

import approvals
import dossier_link
import paths


def lead_key(lead: dict) -> str:
    """Lead ids start again in every new file, so the queue knows a lead by who wrote what."""
    return hashlib.sha256(json.dumps([lead["email"], lead["message"]]).encode()).hexdigest()


def next_companies(db, queue, tiers: list[str]) -> list[dict]:
    """[{company, domain, leads}], best lead first, without leads that are already queued."""
    done = {r["lead_key"] for r in queue.execute("SELECT lead_key FROM replies")}
    found: dict[str, dict] = {}
    for row in db.execute(f"""
            SELECT r.lead_id, r.matched_company AS company, c.domain, c.industry, r.final_tier AS tier, r.score,
                   r.routing AS queue, l.first_name, l.last_name, l.email, l.title, l.message
            FROM v_final_routing r JOIN leads l USING (lead_id) JOIN companies c ON c.company_name = r.matched_company
            WHERE r.final_tier IN ({','.join('?' * len(tiers))})
            ORDER BY r.final_tier, r.score DESC, r.lead_id""", tiers):
        lead = dict(row)
        if lead_key(lead) not in done:
            found.setdefault(lead["company"], {"company": lead["company"], "domain": lead["domain"],
                                               "industry": lead["industry"], "leads": []})["leads"].append(lead)
    return list(found.values())


def hand_off(company: dict, queue, budget: dossier_link.Budget) -> list[int]:
    """Builds the dossier, drafts and queues a reply for each lead. Returns the new queue ids."""
    agent = dossier_link.pipeline()
    with budget.metered():
        dossier = agent.run(company["company"], company["domain"], channels=(), budget_usd=budget.remaining(),
                            context=f"Industry on file: {company['industry'] or 'unknown'}.")
    angle = next((a for a in dossier.angles if a["verified_ids"]), None)
    added = []
    for lead in company["leads"]:
        with budget.metered(fresh_ledger=False):
            try:
                draft = agent.draft_reply(dossier, {"title": lead["title"], "message": lead["message"]})
                problems = "; ".join(draft["report"][-1]["problems"])
            except Exception as e:  # the dossier is paid for and useful, so the rep gets it without a draft
                draft, problems = {"text": None}, f"the draft could not be written ({type(e).__name__}: {e})"
        name = " ".join(filter(None, [lead["first_name"].strip(), lead["last_name"].strip()]))
        text = draft["text"] and draft["text"].replace("{{first_name}}", lead["first_name"].strip() or "there").replace(
            "{{sender_name}}", os.environ.get("REP_NAME") or "{{sender_name}}")
        reply_id = approvals.add(queue, {
            "lead_key": lead_key(lead), "lead_id": lead["lead_id"], "name": name, "email": lead["email"],
            "title": lead["title"], "company": company["company"], "tier": lead["tier"], "score": lead["score"],
            "queue": lead["queue"], "message": lead["message"], "draft": text, "problems": problems or None,
            "angle": f"{angle['angle']} ({angle['evidence'][0]['statement']})" if angle else None,
            "dossier_path": dossier.path})
        if reply_id:
            added.append(reply_id)
    return added


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, default=3, help="most companies to research (default 3)")
    ap.add_argument("--budget", type=float, default=1.50, help="most to spend, in dollars (default 1.50)")
    ap.add_argument("--tiers", default="P1,P2", help="which tiers qualify (default P1,P2)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)
    dossier_link.pipeline()  # fail here, with a useful message, before any work
    budget, added = dossier_link.Budget(args.budget), []
    with closing(sqlite3.connect(paths.DB)) as db, closing(approvals.connect()) as queue:
        db.row_factory = sqlite3.Row
        todo = next_companies(db, queue, args.tiers.split(","))
        print(f"{len(todo)} companies with leads to answer, doing at most {args.limit}")
        for company in todo[:args.limit]:
            before = budget.spent
            try:
                ids = hand_off(company, queue, budget)
            except Exception as e:  # one company failing must not stop the rest
                print(f"  {company['company']}: no dossier ({type(e).__name__}: {e})")
                continue
            added += ids
            print(f"  {company['company']}: {len(ids)} replies queued, ${budget.spent - before:.2f}")
    print(f"{len(added)} replies waiting for approval, ${budget.spent:.2f} spent. See: python src/approvals.py list")


if __name__ == "__main__":
    main()
