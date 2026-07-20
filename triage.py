"""
triage.py — single entry point for the pipeline: match, classify, score, brief.

Usage:
    python triage.py                  # runs against whatever's in data/leads.csv
    python triage.py path/to/leads.csv  # copies that file in first, then runs

Runs in order: match_company.py -> classify_leads.py -> build_scoring_db.py ->
run_scoring.py -> generate_briefs.py, then prints a summary report.

Deliberately excludes enrich_companies.py from this flow. Enrichment is a
periodic, cached, real-network step (company firmographics don't change daily) —
re-scraping the web on every single triage run would be wasteful and would hit
SEC/Wikipedia/company sites far more than necessary. Run it separately, on your
own schedule: python src/enrich_companies.py
"""

import argparse
import shutil
import sqlite3
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"

STEPS = [
    ("Company matching", "match_company.py"),
    ("Lead classification", "classify_leads.py"),
    ("Building scoring database", "build_scoring_db.py"),
    ("Running SQL scoring engine", "run_scoring.py"),
    ("Generating triage briefs", "generate_briefs.py"),
]


def run_step(label: str, script: str):
    print(f"\n{'=' * 70}\n{label}\n{'=' * 70}")
    result = subprocess.run([sys.executable, str(SRC / script)], cwd=ROOT)
    if result.returncode != 0:
        print(f"\n!!! {script} failed (exit code {result.returncode}) — stopping pipeline.")
        sys.exit(result.returncode)


def print_summary_report():
    conn = sqlite3.connect(ROOT / "data" / "enrichment.db")
    rows = conn.execute("SELECT final_tier, routing FROM v_final_routing").fetchall()
    conn.close()

    print(f"\n{'=' * 70}\nSUMMARY REPORT\n{'=' * 70}")
    print(f"Total leads processed: {len(rows)}")
    print(f"Tier distribution: {dict(Counter(r[0] for r in rows))}")
    print(f"Routing distribution: {dict(Counter(r[1] for r in rows))}")
    print(f"\nOutputs:")
    print(f"  data/scored_leads.csv    — full scored/tiered table")
    print(f"  data/triage_briefs.csv   — P1/P2 briefs (structured)")
    print(f"  data/triage_briefs.md    — P1/P2 briefs (human-readable)")
    print(f"  data/enrichment.db       — everything, queryable via SQL directly")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("leads_csv", nargs="?",
                    help="optional path to a leads.csv to use instead of data/leads.csv")
    args = ap.parse_args()

    if args.leads_csv:
        dest = ROOT / "data" / "leads.csv"
        shutil.copy(args.leads_csv, dest)
        print(f"Copied {args.leads_csv} -> {dest}")

    for label, script in STEPS:
        run_step(label, script)

    print_summary_report()


if __name__ == "__main__":
    main()
