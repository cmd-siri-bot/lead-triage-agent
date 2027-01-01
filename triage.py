"""Runs the whole pipeline: match, classify, score, brief, then optionally research and hand off.

    python triage.py                          the 400 evaluation leads in data/
    python triage.py my_leads.csv             your own leads, results in runs/my_leads/
    python triage.py my_leads.csv --live 3    also look up 3 unknown companies on the web
    python triage.py my_leads.csv --dossiers 3    also research 3 top companies and draft replies

--live and --dossiers need the account dossier agent and an Anthropic key, and cost money:
roughly $0.10 to $0.25 per company. --budget caps what each of the two may spend.
"""

import argparse
import csv
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent
COLUMNS = ["lead_id", "first_name", "last_name", "email", "company", "title", "country", "employee_range", "message"]


def prepare_run(source: Path, runs: Path = ROOT / "runs", data: Path = ROOT / "data") -> Path:
    """Gives a leads file its own folder, with what we know about companies and none of the evaluation data."""
    with open(source, newline="", encoding="utf-8-sig") as f:  # Excel writes a byte-order mark
        reader = csv.DictReader(f)
        missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise SystemExit(f"{source} is missing column(s): {', '.join(missing)}. Expected: {', '.join(COLUMNS)}")
        rows = [{c: (r[c] or "").strip() for c in COLUMNS} for r in reader]
    ids = [r["lead_id"] for r in rows]
    if not rows or "" in ids or len(set(ids)) != len(ids):
        raise SystemExit(f"{source}: every lead needs its own lead_id, and there must be at least one lead")
    run = runs / source.stem
    run.mkdir(parents=True, exist_ok=True)
    if not (run / "enrichment.db").exists():
        shutil.copy(data / "enrichment.db", run / "enrichment.db")
    with open(run / "leads.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return run


def step(title: str, script: str, *args: str) -> None:
    print(f"\n== {title}", flush=True)
    code = subprocess.run([sys.executable, str(ROOT / "src" / script), *args], cwd=ROOT).returncode
    if code:
        sys.exit(f"{script} failed (exit code {code}), stopping here")


def score_steps() -> None:
    step("Match companies", "match_company.py")
    step("Classify messages", "classify_leads.py")
    step("Load the scoring tables", "build_scoring_db.py")
    step("Score and route", "run_scoring.py")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("leads_csv", nargs="?", type=Path, help="a CSV of leads. Without it, the evaluation set runs")
    ap.add_argument("--live", type=int, default=0, metavar="N", help="look up at most N unknown companies")
    ap.add_argument("--dossiers", type=int, default=0, metavar="N", help="research at most N top companies and draft replies")
    ap.add_argument("--budget", type=float, default=1.50, metavar="USD", help="most each of the two may spend (default 1.50)")
    ap.add_argument("--no-briefs", action="store_true", help="skip the one-paragraph briefs")
    args = ap.parse_args()

    run = prepare_run(args.leads_csv) if args.leads_csv else ROOT / "data"
    os.environ["TRIAGE_RUN_DIR"] = str(run)
    score_steps()
    if args.live:
        step("Look up unknown companies", "enrich_unknown.py", "--limit", str(args.live), "--budget", str(args.budget))
        score_steps()
    if not args.no_briefs:
        step("Write briefs", "generate_briefs.py")
    if args.dossiers:
        step("Research and draft replies", "handoff.py", "--limit", str(args.dossiers), "--budget", str(args.budget))

    with closing(sqlite3.connect(run / "enrichment.db")) as db:
        rows = db.execute("SELECT routing, COUNT(*) FROM v_final_routing GROUP BY routing ORDER BY 2 DESC").fetchall()
    print(f"\n== Done. {sum(n for _, n in rows)} leads, results in {run}")
    for routing, n in rows:
        print(f"  {n:>4}  {routing}")


if __name__ == "__main__":
    main()
