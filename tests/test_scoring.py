import re
import sqlite3

import pytest
from conftest import answer, lead

import build_scoring_db
import icp
import paths


def one(triage, says=None, **changes):
    return triage([lead(**changes)], says)["T1"]


def test_right_person_with_a_need_is_p1(triage):
    row = one(triage)
    assert (row["score"], row["final_tier"], row["routing"]) == ("100", "P1", "ae_queue:mid_market")


def test_large_company_goes_to_the_enterprise_queue(triage):
    assert one(triage, email="a@bigco.example")["routing"] == "ae_queue:enterprise"


def test_points_alone_do_not_make_p1(triage):
    row = one(triage, title="Senior Accountant")
    assert int(row["score"]) >= 75 and row["final_tier"] == "P2"


def test_vague_interest_stops_at_p3(triage):
    row = one(triage, answer("general_research"))
    assert int(row["score"]) >= 75 and row["routing"] == "nurture"


@pytest.mark.parametrize("email,reason", [
    ("a@ramp.com", "competitor"), ("a@coupa.com", "competitor"), ("a@farco.example", "restricted_country"),
    ("a@tinyco.example", "below_hard_floor")])
def test_hard_disqualifiers(triage, email, reason):
    row = one(triage, email=email)
    assert (row["final_tier"], row["dq_reason"], row["routing"]) == ("DQ", reason, "suppress")


def test_unknown_company_goes_to_a_person(triage):
    assert one(triage, email="a@nobody.example")["routing"] == "human_queue:cannot_resolve"


def test_sanctioned_country_on_the_form(triage):
    assert one(triage, email="a@nobody.example", country="Cuba")["dq_reason"] == "restricted_country"
    assert one(triage, country="Iran")["routing"] == "human_queue:check_country"  # our company, their location


# needs_review used to be written to a file that nothing read: unsure leads went straight to reps.
def test_unsure_lead_worth_having_goes_to_a_person(triage):
    for intent in ("active_evaluation", "spam_or_garbage"):
        assert one(triage, answer(intent, 0.45))["routing"] == "human_queue:unsure_intent"


def test_unsure_lead_that_could_never_matter_does_not(triage, monkeypatch):
    """Worth nothing on every other signal, so even a perfect message would not reach P2."""
    rows = [r | {"points": "0"} if r["feature"] in ("industry", "employee_band") else r for r in paths.read_csv(paths.WEIGHTS)]
    paths.write_csv(paths.RUN / "weights.csv", list(rows[0]), rows)
    monkeypatch.setattr(paths, "WEIGHTS", paths.RUN / "weights.csv")
    assert one(triage, answer("spam_or_garbage", 0.7), title="Barista")["routing"] == "suppress"


def test_classifier_outage_never_routes_a_lead_by_guesswork(triage):
    row = one(triage, RuntimeError("down"))
    assert row["routing"] == "human_queue:classifier_unavailable"


def test_competitor_style_questions_from_a_customer_sized_company(triage):
    assert one(triage, answer("competitor_recon"))["routing"] == "human_queue:possible_competitor"


def test_penalties(triage):
    clean = int(one(triage)["score"])
    assert int(one(triage, email="a@gmail.com", company="Strongco")["score"]) == clean - 5
    assert int(one(triage, email="a@gmail.com", company="Strong co")["score"]) == clean - 10  # matched by similarity


def test_size_between_the_bands_is_not_called_enterprise(triage, db):
    one(triage, email="a@smallco.example")
    assert db.execute("SELECT employee_band FROM v_scored_leads").fetchone()[0] == "small"


def test_sql_bands_agree_with_python(triage, db):
    triage([lead()])
    for n in [0, 9, 10, 24, 25, 49, 50, 99, 100, 1000, 1001, 5000, 5001, 400_000]:
        found = db.execute("SELECT band FROM employee_bands WHERE ? BETWEEN min_n AND max_n", (n,)).fetchall()
        assert found == [(icp.employee_band(n),)]
    for stage in ("seed", "series_a", "series_b", "public"):
        assert db.execute("SELECT band FROM funding_bands WHERE stage = ?", (stage,)).fetchone()[0] == icp.funding_band(stage)


def test_every_band_has_points(triage, db):
    triage([lead()])
    for feature, query in {"employee_band": "SELECT band FROM employee_bands", "revenue_funding": "SELECT band FROM funding_bands"}.items():
        for (band,) in db.execute(query).fetchall():
            assert db.execute("SELECT 1 FROM scoring_weights WHERE feature = ? AND value = ?", (feature, band)).fetchone()


def test_country_names_cover_the_icp():
    codes = {c for codes in icp.load()["geography"].values() for c in codes}
    assert codes <= set(build_scoring_db.COUNTRY_NAMES)


def test_scoring_never_reads_the_answer_key():
    sql = (paths.ROOT / "sql" / "scoring_engine.sql").read_text()
    assert not re.search(r"\blabels\b", re.sub(r"--.*", "", sql))


def test_no_numbers_hidden_in_the_sql():
    sql = re.sub(r"--.*|'[^']*'", "", (paths.ROOT / "sql" / "scoring_engine.sql").read_text())
    assert set(re.findall(r"(?<![\w.])\d+", sql)) <= {"0", "1", "100"}  # 100 turns a confidence into a percentage


def test_real_leads_leave_no_answer_key_behind(triage, db):
    triage([lead()])
    assert not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'labels'").fetchone()


def test_shipped_results_match_the_shipped_code(monkeypatch, tmp_path):
    """data/ is what the README quotes. Re-score it and compare."""
    import run_scoring
    for name in ("leads.csv", "labels.csv", "company_matches.csv", "lead_classifications.csv"):
        (tmp_path / name).write_bytes((paths.DATA / name).read_bytes())
    monkeypatch.setattr(paths, "SEED", paths.DATA / "companies_seed.csv")
    build_scoring_db.main()
    with sqlite3.connect(paths.DB) as db:
        rows = {r["lead_id"]: r for r in run_scoring.score(db)}
    db.close()
    for want in paths.read_csv(paths.DATA / "scored_leads.csv"):
        got = rows[want["lead_id"]]
        assert (str(got["score"]), got["final_tier"], got["routing"]) == (want["score"], want["final_tier"], want["routing"])
