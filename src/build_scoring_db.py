"""
build_scoring_db.py — loads all CSV sources into enrichment.db so the SQL scoring
engine has everything it needs in one place: leads, companies (structured
firmographics), company_matches (Phase 2), lead_classifications (Phase 3 step 1),
scoring_weights, and a geography reference table.

`labels` is loaded too, but ONLY for eval/validation queries — the scoring engine
itself must never join against it, or the whole exercise is circular. Production
wouldn't have this table at all.

Usage: python src/build_scoring_db.py
"""

import csv
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_FILE = ROOT / "data" / "enrichment.db"

GEOGRAPHY = [
    ("US", "primary"), ("CA", "primary"),
    ("UK", "secondary"), ("IE", "secondary"), ("NL", "secondary"), ("DE", "secondary"),
    ("FR", "secondary"), ("AU", "secondary"), ("NZ", "secondary"), ("IL", "secondary"),
]


def load_csv_table(conn, csv_path, table_name, columns_sql, pk_col):
    conn.execute(f"DROP TABLE IF EXISTS {table_name}")
    conn.execute(f"CREATE TABLE {table_name} ({columns_sql})")
    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return 0
    cols = list(rows[0].keys())
    placeholders = ",".join("?" * len(cols))
    conn.executemany(f"INSERT INTO {table_name} ({','.join(cols)}) VALUES ({placeholders})",
                     [[r[c] for c in cols] for r in rows])
    return len(rows)


def main():
    conn = sqlite3.connect(DB_FILE)

    n = load_csv_table(conn, ROOT / "data" / "leads.csv", "leads", """
        lead_id TEXT PRIMARY KEY, first_name TEXT, last_name TEXT, email TEXT,
        company TEXT, title TEXT, country TEXT, employee_range TEXT, message TEXT""", "lead_id")
    print(f"leads: {n} rows")

    n = load_csv_table(conn, ROOT / "data" / "labels.csv", "labels", """
        lead_id TEXT PRIMARY KEY, true_tier TEXT, true_intent TEXT, true_company TEXT,
        true_persona_class TEXT, dq_reason TEXT, source_bucket TEXT, notes TEXT""", "lead_id")
    print(f"labels: {n} rows  (EVAL ONLY — never joined by the scoring engine itself)")

    n = load_csv_table(conn, ROOT / "data" / "companies_seed.csv", "companies", """
        company_name TEXT PRIMARY KEY, domain TEXT, industry TEXT, industry_tier TEXT,
        employee_count_est INTEGER, geography TEXT, funding_stage TEXT,
        is_competitor TEXT, notes TEXT""", "company_name")
    print(f"companies: {n} rows")

    n = load_csv_table(conn, ROOT / "data" / "company_matches.csv", "company_matches", """
        lead_id TEXT PRIMARY KEY, matched_company TEXT, method TEXT,
        confidence REAL, flagged TEXT""", "lead_id")
    print(f"company_matches: {n} rows")

    n = load_csv_table(conn, ROOT / "data" / "lead_classifications.csv", "lead_classifications", """
        lead_id TEXT PRIMARY KEY, role TEXT, intent TEXT, method TEXT""", "lead_id")
    print(f"lead_classifications: {n} rows")

    conn.execute("DROP TABLE IF EXISTS scoring_weights")
    conn.execute("CREATE TABLE scoring_weights (feature TEXT, value TEXT, points INTEGER, notes TEXT)")
    with open(ROOT / "config" / "scoring_weights.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    conn.executemany("INSERT INTO scoring_weights (feature, value, points, notes) VALUES (?,?,?,?)",
                     [(r["feature"], r["value"], int(r["points"]), r["notes"]) for r in rows])
    print(f"scoring_weights: {len(rows)} rows")

    conn.execute("DROP TABLE IF EXISTS geography_ref")
    conn.execute("CREATE TABLE geography_ref (country_code TEXT PRIMARY KEY, geo_band TEXT)")
    conn.executemany("INSERT INTO geography_ref (country_code, geo_band) VALUES (?,?)", GEOGRAPHY)
    print(f"geography_ref: {len(GEOGRAPHY)} rows")

    # Numeric thresholds as a config table too — same "auditable/tunable without
    # touching code" philosophy as scoring_weights, applied to the cutoffs the
    # scoring views reference (employee bands, tier score thresholds).
    conn.execute("DROP TABLE IF EXISTS dq_thresholds")
    conn.execute("CREATE TABLE dq_thresholds (name TEXT PRIMARY KEY, value INTEGER, notes TEXT)")
    thresholds = [
        ("hard_floor_employees", 10, "below this -> hard DQ regardless of everything else"),
        ("below_floor_employees", 25, "below this -> soft penalty via employee_band scoring"),
        ("sweet_spot_min", 100, "employee count sweet-spot lower bound"),
        ("sweet_spot_max", 1000, "employee count sweet-spot upper bound"),
        ("sellable_min", 50, "sellable range lower bound"),
        ("sellable_max", 5000, "sellable range upper bound (above this -> above_ceiling)"),
        ("p1_score_threshold", 75, "minimum score for P1, still gated by persona+intent"),
        ("p2_score_threshold", 55, "minimum score for P2"),
        ("p3_score_threshold", 30, "minimum score for P3; below this -> DQ"),
    ]
    conn.executemany("INSERT INTO dq_thresholds (name, value, notes) VALUES (?,?,?)", thresholds)
    print(f"dq_thresholds: {len(thresholds)} rows")

    conn.commit()
    conn.close()
    print(f"\nAll tables loaded into {DB_FILE}")


if __name__ == "__main__":
    main()
