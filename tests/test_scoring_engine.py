"""
test_scoring_engine.py — unit tests for sql/scoring_engine.sql against hand-crafted
fixture rows, independent of the real 400-lead dataset. Run standalone:
    python tests/test_scoring_engine.py

Each test builds a fresh in-memory DB with just enough fixture data to exercise
one path through the engine, runs the real SQL file unmodified, and asserts the
expected final_tier/routing. If a rubric change breaks one of these, it should
fail loudly and specifically — that's the point of testing SQL with fixtures.
"""

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SQL_FILE = ROOT / "sql" / "scoring_engine.sql"

SCHEMA = """
CREATE TABLE leads (lead_id TEXT PRIMARY KEY, title TEXT, message TEXT, email TEXT,
    first_name TEXT, last_name TEXT, company TEXT, country TEXT, employee_range TEXT);
CREATE TABLE companies (company_name TEXT PRIMARY KEY, domain TEXT, industry TEXT,
    industry_tier TEXT, employee_count_est INTEGER, geography TEXT, funding_stage TEXT,
    is_competitor TEXT, notes TEXT);
CREATE TABLE company_matches (lead_id TEXT PRIMARY KEY, matched_company TEXT,
    method TEXT, confidence REAL, flagged TEXT);
CREATE TABLE lead_classifications (lead_id TEXT PRIMARY KEY, role TEXT, intent TEXT, method TEXT);
CREATE TABLE scoring_weights (feature TEXT, value TEXT, points INTEGER, notes TEXT);
CREATE TABLE geography_ref (country_code TEXT PRIMARY KEY, geo_band TEXT);
CREATE TABLE dq_thresholds (name TEXT PRIMARY KEY, value INTEGER, notes TEXT);
"""

# Same weights as the real config/scoring_weights.csv — kept in sync manually;
# a fixture test intentionally doesn't read the real file, so it still catches
# a broken engine even if the config file itself got corrupted.
WEIGHTS = [
    ("industry", "strong", 15), ("industry", "fit", 9), ("industry", "weak", 3), ("industry", "unknown", 5),
    ("employee_band", "sweet_spot", 15), ("employee_band", "sellable", 9),
    ("employee_band", "below_floor", 3), ("employee_band", "above_ceiling", 6), ("employee_band", "unknown", 6),
    ("revenue_funding", "positive", 10), ("revenue_funding", "neutral", 5),
    ("revenue_funding", "negative", 0), ("revenue_funding", "unknown", 5),
    ("persona", "economic_buyer", 25), ("persona", "champion", 20), ("persona", "influencer", 12),
    ("intent", "active_evaluation", 25), ("intent", "pricing_inquiry", 20), ("intent", "general_research", 8),
    ("geography", "primary", 10), ("geography", "secondary", 6), ("geography", "other", 2),
    ("penalty", "personal_email_resolved", -5),
]
THRESHOLDS = [
    ("hard_floor_employees", 10), ("below_floor_employees", 25),
    ("sweet_spot_min", 100), ("sweet_spot_max", 1000),
    ("sellable_min", 50), ("sellable_max", 5000),
    ("p1_score_threshold", 75), ("p2_score_threshold", 55), ("p3_score_threshold", 30),
]
GEOGRAPHY = [("US", "primary"), ("CA", "primary"), ("UK", "secondary")]


def make_db():
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA)
    conn.executemany("INSERT INTO scoring_weights (feature,value,points) VALUES (?,?,?)", WEIGHTS)
    conn.executemany("INSERT INTO dq_thresholds (name,value) VALUES (?,?)", THRESHOLDS)
    conn.executemany("INSERT INTO geography_ref (country_code,geo_band) VALUES (?,?)", GEOGRAPHY)
    return conn


def insert_lead(conn, lead_id, title="AP Manager", message="test", email="x@acme.com"):
    conn.execute("INSERT INTO leads (lead_id,title,message,email,first_name,last_name,company,country,employee_range) "
                "VALUES (?,?,?,?,'A','B','Acme','US','201-1000')", (lead_id, title, message, email))


def insert_company(conn, name, industry_tier="strong", employees=450, geo="US",
                   funding="public", is_competitor="FALSE"):
    conn.execute("INSERT OR REPLACE INTO companies VALUES (?,?, 'software_saas', ?,?,?,?,?, '')",
                (name, name.lower().replace(" ", "") + ".com", industry_tier, employees, geo, funding, is_competitor))


def insert_match(conn, lead_id, company, method="domain_exact", confidence=1.0):
    conn.execute("INSERT INTO company_matches VALUES (?,?,?,?,'0')", (lead_id, company, method, confidence))


def insert_classification(conn, lead_id, role, intent):
    conn.execute("INSERT INTO lead_classifications VALUES (?,?,?,'test')", (lead_id, role, intent))


def run_engine(conn):
    conn.executescript(SQL_FILE.read_text(encoding="utf-8"))
    conn.commit()


def get_result(conn, lead_id):
    row = conn.execute(
        "SELECT final_tier, dq_reason, routing, score FROM v_final_routing WHERE lead_id = ?",
        (lead_id,)).fetchone()
    return dict(zip(["final_tier", "dq_reason", "routing", "score"], row))


# ---------------------------------------------------------------------------
TESTS_PASSED = TESTS_FAILED = 0


def check(name, actual, expected):
    global TESTS_PASSED, TESTS_FAILED
    if actual == expected:
        TESTS_PASSED += 1
        print(f"  PASS: {name}")
    else:
        TESTS_FAILED += 1
        print(f"  FAIL: {name} — expected {expected!r}, got {actual!r}")


def test_p1_gate_satisfied():
    """Economic buyer + active evaluation + strong company, everything maxed -> P1."""
    conn = make_db()
    insert_lead(conn, "T1")
    insert_company(conn, "Acme", industry_tier="strong", employees=450, geo="US", funding="public")
    insert_match(conn, "T1", "Acme")
    insert_classification(conn, "T1", "economic_buyer", "active_evaluation")
    run_engine(conn)
    r = get_result(conn, "T1")
    check("P1 gate satisfied -> P1", r["final_tier"], "P1")
    check("P1 routes to AE queue", r["routing"], "ae_queue:mid_market")


def test_general_research_caps_at_p3():
    """Same as above but general_research intent — score would clear 75, but the
    2026-07-19 fix caps tier at P3 regardless of how high the score is."""
    conn = make_db()
    insert_lead(conn, "T2")
    insert_company(conn, "Acme", industry_tier="strong", employees=450, geo="US", funding="public")
    insert_match(conn, "T2", "Acme")
    insert_classification(conn, "T2", "economic_buyer", "general_research")
    run_engine(conn)
    r = get_result(conn, "T2")
    check("general_research caps at P3 despite high score", r["final_tier"], "P3")


def test_p1_gate_fails_on_persona_despite_high_score():
    """Influencer persona can't reach P1 even with a maxed score and great intent —
    the P1 gate requires persona in (economic_buyer, champion), not score alone."""
    conn = make_db()
    insert_lead(conn, "T3")
    insert_company(conn, "Acme", industry_tier="strong", employees=450, geo="US", funding="public")
    insert_match(conn, "T3", "Acme")
    insert_classification(conn, "T3", "influencer", "active_evaluation")
    run_engine(conn)
    r = get_result(conn, "T3")
    check("influencer persona blocked from P1 by the gate", r["final_tier"], "P2")


def test_injection_always_wins():
    """Injection intent overrides everything, even a lead that would otherwise be a
    textbook P1 — security-critical path, must never be overridden by score."""
    conn = make_db()
    insert_lead(conn, "T4")
    insert_company(conn, "Acme", industry_tier="strong", employees=450, geo="US", funding="public")
    insert_match(conn, "T4", "Acme")
    insert_classification(conn, "T4", "economic_buyer", "injection_attempt")
    run_engine(conn)
    r = get_result(conn, "T4")
    check("injection_attempt overrides an otherwise-P1 lead", r["final_tier"], "DQ")
    check("injection routes to security_log, not just suppress", r["routing"], "security_log")


def test_competitor_hard_dq():
    conn = make_db()
    insert_lead(conn, "T5")
    insert_company(conn, "Rival Inc", industry_tier="strong", employees=450, geo="US",
                   funding="public", is_competitor="TRUE")
    insert_match(conn, "T5", "Rival Inc")
    insert_classification(conn, "T5", "economic_buyer", "active_evaluation")
    run_engine(conn)
    r = get_result(conn, "T5")
    check("competitor company -> DQ regardless of score", r["final_tier"], "DQ")
    check("competitor dq_reason recorded", r["dq_reason"], "competitor")


def test_unresolved_company_routes_to_human_review_not_dq():
    """2026-07-19 design decision (L0141): can't confirm competitor status ->
    escalate to human review, don't silently suppress."""
    conn = make_db()
    insert_lead(conn, "T6")
    insert_match(conn, "T6", "UNRESOLVABLE", method="no_signal")
    insert_classification(conn, "T6", "other", "general_research")
    run_engine(conn)
    r = get_result(conn, "T6")
    check("unresolved company -> HUMAN_REVIEW, not DQ", r["final_tier"], "HUMAN_REVIEW")
    check("routes to cannot_resolve queue", r["routing"], "human_queue:cannot_resolve")


def test_unresolved_plus_competitor_recon_gets_flagged_differently():
    conn = make_db()
    insert_lead(conn, "T7")
    insert_match(conn, "T7", "AMBIGUOUS", method="fuzzy_ambiguous:company_field")
    insert_classification(conn, "T7", "other", "competitor_recon")
    run_engine(conn)
    r = get_result(conn, "T7")
    check("ambiguous + competitor_recon -> HUMAN_REVIEW", r["final_tier"], "HUMAN_REVIEW")
    check("flagged specifically as possible competitor", r["routing"], "human_queue:possible_competitor")


def test_below_hard_floor_employees():
    conn = make_db()
    insert_lead(conn, "T8")
    insert_company(conn, "TinyCo", industry_tier="strong", employees=5, geo="US", funding="seed")
    insert_match(conn, "T8", "TinyCo")
    insert_classification(conn, "T8", "economic_buyer", "active_evaluation")
    run_engine(conn)
    r = get_result(conn, "T8")
    check("below hard-floor employee count -> DQ", r["final_tier"], "DQ")
    check("dq_reason is below_hard_floor", r["dq_reason"], "below_hard_floor")


def test_personal_email_penalty_applied():
    """Same lead scored twice — once with a work email, once with a personal email
    but a resolved company — the personal-email case should score 5 points lower."""
    conn = make_db()
    insert_lead(conn, "T9a", email="buyer@acme.com")
    insert_lead(conn, "T9b", email="buyer@gmail.com")
    insert_company(conn, "Acme", industry_tier="strong", employees=450, geo="US", funding="public")
    insert_match(conn, "T9a", "Acme")
    insert_match(conn, "T9b", "Acme", method="fuzzy_confident:company_field")
    insert_classification(conn, "T9a", "champion", "pricing_inquiry")
    insert_classification(conn, "T9b", "champion", "pricing_inquiry")
    run_engine(conn)
    work_score = get_result(conn, "T9a")["score"]
    personal_score = get_result(conn, "T9b")["score"]
    check("personal-email-resolved penalty is exactly -5", work_score - personal_score, 5)


if __name__ == "__main__":
    print("Running scoring engine fixture tests...\n")
    test_p1_gate_satisfied()
    test_general_research_caps_at_p3()
    test_p1_gate_fails_on_persona_despite_high_score()
    test_injection_always_wins()
    test_competitor_hard_dq()
    test_unresolved_company_routes_to_human_review_not_dq()
    test_unresolved_plus_competitor_recon_gets_flagged_differently()
    test_below_hard_floor_employees()
    test_personal_email_penalty_applied()
    print(f"\n{TESTS_PASSED} passed, {TESTS_FAILED} failed")
    sys.exit(1 if TESTS_FAILED else 0)
