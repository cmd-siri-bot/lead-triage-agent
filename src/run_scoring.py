"""Runs the SQL scoring engine and writes scored_leads.csv.

When an answer key exists it prints how the result compares. The scoring itself never reads it.

    python src/run_scoring.py
"""

import csv
import sqlite3
from collections import Counter
from contextlib import closing

import paths

SQL_FILE = paths.ROOT / "sql" / "scoring_engine.sql"
COLUMNS = ["lead_id", "matched_company", "role", "intent", "match_method", "match_confidence", "score", "final_tier",
           "dq_reason", "routing"]


def score(db) -> list[dict]:
    db.executescript(SQL_FILE.read_text(encoding="utf-8"))
    return [dict(zip(COLUMNS, r, strict=True)) for r in
            db.execute(f"SELECT {','.join(COLUMNS)} FROM v_final_routing ORDER BY lead_id")]


def print_evaluation(rows: list[dict], labels: dict[str, dict]) -> None:
    tiers = [(labels[r["lead_id"]]["true_tier"], r["final_tier"]) for r in rows]
    right = sum(a == b for a, b in tiers)
    hits = tiers.count(("P1", "P1"))
    said, real = sum(got == "P1" for _, got in tiers), sum(want == "P1" for want, _ in tiers)
    print(f"\nTier accuracy: {right}/{len(tiers)} ({100 * right / len(tiers):.1f}%)")
    print(f"P1 precision:  {hits}/{said}\nP1 recall:     {hits}/{real}")
    for (want, got), n in Counter(t for t in tiers if t[0] != t[1]).most_common():
        print(f"  {want} -> {got}: {n}")


def main():
    with closing(sqlite3.connect(paths.DB)) as db:
        rows = score(db)
    with open(paths.RUN / "scored_leads.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Scored {len(rows)} leads")
    print("Tiers:", dict(Counter(r["final_tier"] for r in rows)))
    print("Destinations:", dict(Counter(r["routing"] for r in rows).most_common()))
    labels = paths.read_labels()
    if labels:
        print_evaluation(rows, labels)


if __name__ == "__main__":
    main()
