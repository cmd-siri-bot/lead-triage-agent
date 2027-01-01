"""Where a run reads and writes. triage.py sets TRIAGE_RUN_DIR for anyone else's leads,
so scoring a new file never overwrites the 400 evaluation leads in data/."""

import csv
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DATA = ROOT / "data"
RUN = Path(os.environ.get("TRIAGE_RUN_DIR") or DATA)
DB = RUN / "enrichment.db"
LEADS = RUN / "leads.csv"
LABELS = RUN / "labels.csv"          # the answer key. Only the evaluation set has one
# What we paid to find out about companies. Shared by every run, so nothing is bought twice.
RESEARCH = Path(os.environ.get("TRIAGE_RESEARCH_DIR") or DATA)
LIVE_DB = RESEARCH / "live_companies.db"
DOSSIER_DB = RESEARCH / "dossier.db"
SEED = DATA / "companies_seed.csv"
ICP = Path(os.environ.get("TRIAGE_ICP") or ROOT / "config" / "icp.yaml")
WEIGHTS = ROOT / "config" / "scoring_weights.csv"


def read_csv(path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def read_labels() -> dict[str, dict]:
    """{lead_id: label}, or {} for real leads. Nothing but a printed evaluation may use this."""
    return {r["lead_id"]: r for r in read_csv(LABELS)} if LABELS.exists() else {}


def write_csv(path, fields: list[str], rows) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
