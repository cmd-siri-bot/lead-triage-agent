"""
run_scoring.py — Phase 3: execute the SQL scoring engine and produce the scored/
tiered/routed output table, then validate against labels.csv (eval only — the
scoring engine itself never sees labels.csv).

Usage: python src/run_scoring.py
"""

import csv
import sqlite3
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_FILE = ROOT / "data" / "enrichment.db"
SQL_FILE = ROOT / "sql" / "scoring_engine.sql"
OUT_FILE = ROOT / "data" / "scored_leads.csv"


def main():
    conn = sqlite3.connect(DB_FILE)
    conn.executescript(SQL_FILE.read_text(encoding="utf-8"))
    conn.commit()

    cols = ["lead_id", "matched_company", "role", "intent", "match_method",
           "match_confidence", "score", "final_tier", "dq_reason", "routing"]
    rows = conn.execute(f"SELECT {','.join(cols)} FROM v_final_routing").fetchall()

    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        w.writerows(rows)

    by_id = {r[0]: dict(zip(cols, r)) for r in rows}
    print(f"Scored {len(rows)} leads -> {OUT_FILE}\n")
    print("Tier distribution:", dict(Counter(r["final_tier"] for r in by_id.values())))
    print("Routing distribution:", dict(Counter(r["routing"] for r in by_id.values())))

    # --- Validate against labels.csv (eval only, never joined into the SQL itself) ---
    labels = {r["lead_id"]: r for r in csv.DictReader(open(ROOT / "data" / "labels.csv"))}

    tier_correct = 0
    confusion = Counter()
    for lid, lab in labels.items():
        true_tier = lab["true_tier"]
        got_tier = by_id[lid]["final_tier"]
        confusion[(true_tier, got_tier)] += 1
        if got_tier == true_tier:
            tier_correct += 1

    p1_true = [lid for lid, lab in labels.items() if lab["true_tier"] == "P1"]
    p1_got = [lid for lid, r in by_id.items() if r["final_tier"] == "P1"]
    p1_true_positive = len(set(p1_true) & set(p1_got))
    p1_precision = p1_true_positive / len(p1_got) if p1_got else 0.0
    p1_recall = p1_true_positive / len(p1_true) if p1_true else 0.0

    print(f"\nTier accuracy (P1/P2/P3/DQ/HUMAN_REVIEW, {len(labels)} leads): "
         f"{tier_correct}/{len(labels)} ({tier_correct/len(labels)*100:.1f}%)")
    print(f"P1 precision: {p1_precision*100:.1f}% ({p1_true_positive}/{len(p1_got)} predicted P1 are correct)")
    print(f"P1 recall:    {p1_recall*100:.1f}% ({p1_true_positive}/{len(p1_true)} true P1 were caught)")

    print("\nConfusion matrix (true -> predicted), errors only, sorted by frequency:")
    for (true, got), count in sorted(confusion.items(), key=lambda x: -x[1]):
        if true != got:
            print(f"  {true} -> {got}: {count}")

    conn.close()


if __name__ == "__main__":
    main()
