"""Loads everything the SQL scoring engine reads into enrichment.db.

Weights and score thresholds come from config/scoring_weights.csv. Size bands, funding
bands and geography come from config/icp.yaml. Nothing is hardcoded in the SQL.

    python src/build_scoring_db.py
"""

import json
import sqlite3
from contextlib import closing

import icp
import paths

# The form sends a country name, the company file has codes.
COUNTRY_NAMES = {
    "US": ["united states", "usa", "u.s.", "united states of america"], "CA": ["canada"],
    "UK": ["united kingdom", "gb", "great britain", "england", "scotland", "wales"], "IE": ["ireland"],
    "NL": ["netherlands", "the netherlands"], "DE": ["germany"], "FR": ["france"], "AU": ["australia"],
    "NZ": ["new zealand"], "IL": ["israel"], "CU": ["cuba"], "IR": ["iran", "iran, islamic republic of"],
    "KP": ["north korea", "korea, democratic people's republic of"], "SY": ["syria", "syrian arab republic"],
}
# The size dropdown, as one number. Used only when the company itself is unknown.
RANGE_ESTIMATES = {"1-10": 5, "11-50": 30, "51-200": 125, "201-1000": 500, "1001-5000": 2500, "5000+": 8000}


def load_table(db, name: str, columns: str, rows: list[dict], keep_empty: bool = False) -> None:
    """An empty cell becomes NULL, meaning unknown, unless `keep_empty`."""
    db.execute(f"DROP TABLE IF EXISTS {name}")
    db.execute(f"CREATE TABLE {name} ({columns})")
    fields = [c.split()[0] for c in columns.split(",")]
    db.executemany(f"INSERT INTO {name} ({','.join(fields)}) VALUES ({','.join('?' * len(fields))})",
                   [[r.get(f) if keep_empty or r.get(f) != "" else None for f in fields] for r in rows])


def geography_rows(config: dict) -> list[dict]:
    rows = []
    for band, codes in config["geography"].items():
        for code in codes:
            rows += [{"country": name, "band": band} for name in [code.lower(), *COUNTRY_NAMES.get(code, [])]]
    return rows


def employee_band_rows(config: dict) -> list[dict]:
    """Ranges that cover every headcount exactly once, in the order icp.employee_band tests them."""
    r = config["firmographics"]["employee_range"]
    (sweet_lo, sweet_hi), (sell_lo, sell_hi) = r["sweet_spot"], r["sellable"]
    edges = [("below_floor", 0, r["below_floor"] - 1), ("small", r["below_floor"], sell_lo - 1),
             ("sellable", sell_lo, sweet_lo - 1), ("sweet_spot", sweet_lo, sweet_hi),
             ("sellable", sweet_hi + 1, sell_hi), ("above_ceiling", sell_hi + 1, 10 ** 9)]
    return [{"band": b, "min_n": lo, "max_n": hi} for b, lo, hi in edges if lo <= hi]


def live_companies() -> list[dict]:
    """Companies enrich_unknown.py looked up, in the shape of companies_seed.csv.

    Rows are joined by name, so a second "Bolt" becomes "Bolt (bolt.example)"."""
    if not paths.LIVE_DB.exists():
        return []
    with closing(sqlite3.connect(paths.LIVE_DB)) as db:
        found = [json.loads(c) for (c,) in db.execute(
            "SELECT company FROM live_companies WHERE company IS NOT NULL ORDER BY domain")]
    taken = {r["company_name"] for r in paths.read_csv(paths.SEED)}
    for row in found:
        if row["company_name"] in taken:
            row["company_name"] = f"{row['company_name']} ({row['domain']})"
        taken.add(row["company_name"])
    return found


def main():
    config = icp.load()
    weights = paths.read_csv(paths.WEIGHTS)
    with closing(sqlite3.connect(paths.DB)) as db, db:
        load_table(db, "leads", "lead_id TEXT PRIMARY KEY, first_name TEXT, last_name TEXT, email TEXT, company TEXT, "
                                "title TEXT, country TEXT, employee_range TEXT, message TEXT",
                   paths.read_csv(paths.LEADS), keep_empty=True)  # form text stays text
        load_table(db, "company_matches", "lead_id TEXT PRIMARY KEY, matched_company TEXT, method TEXT, "
                                          "confidence REAL, flagged INTEGER, is_competitor INTEGER, is_personal_email INTEGER",
                   paths.read_csv(paths.RUN / "company_matches.csv"))
        load_table(db, "lead_classifications", "lead_id TEXT PRIMARY KEY, role TEXT, intent TEXT, method TEXT, "
                                               "needs_review INTEGER, review_reason TEXT",
                   paths.read_csv(paths.RUN / "lead_classifications.csv"))
        load_table(db, "companies", "company_name TEXT PRIMARY KEY, domain TEXT, industry TEXT, industry_tier TEXT, "
                                    "employee_count_est INTEGER, geography TEXT, funding_stage TEXT, is_competitor TEXT, "
                                    "notes TEXT",
                   [*paths.read_csv(paths.SEED), *live_companies()])
        load_table(db, "scoring_weights", "feature TEXT, value TEXT, points INTEGER, notes TEXT", weights)
        load_table(db, "geography_ref", "country TEXT PRIMARY KEY, band TEXT", geography_rows(config))
        load_table(db, "employee_bands", "band TEXT, min_n INTEGER, max_n INTEGER", employee_band_rows(config))
        load_table(db, "funding_bands", "stage TEXT PRIMARY KEY, band TEXT",
                   [{"stage": s, "band": key.split("_")[0]}
                    for key, stages in config["firmographics"]["funding_stage"].items() for s in stages])
        load_table(db, "range_estimates", "employee_range TEXT PRIMARY KEY, employees INTEGER",
                   [{"employee_range": k, "employees": v} for k, v in RANGE_ESTIMATES.items()])
        load_table(db, "thresholds", "name TEXT PRIMARY KEY, value INTEGER", [
            *({"name": r["value"], "value": r["points"]} for r in weights if r["feature"] == "threshold"),
            {"name": "hard_floor_employees", "value": config["firmographics"]["employee_range"]["hard_floor"]}])
        # The answer key, for the error-analysis queries. The scoring views never read it.
        db.execute("DROP TABLE IF EXISTS labels")
        if paths.LABELS.exists():
            load_table(db, "labels", "lead_id TEXT PRIMARY KEY, true_tier TEXT, true_intent TEXT, true_company TEXT, "
                                     "true_persona_class TEXT, dq_reason TEXT, source_bucket TEXT, notes TEXT",
                       paths.read_csv(paths.LABELS))
        counts = {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("leads", "companies", "company_matches", "lead_classifications")}
    print(f"Loaded into {paths.DB}: {counts}")


if __name__ == "__main__":
    main()
