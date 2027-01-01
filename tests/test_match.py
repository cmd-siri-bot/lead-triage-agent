import json
import sqlite3

import pytest
from conftest import lead

import enrich_unknown
import llm_backends
import match_company as m
import paths


@pytest.fixture
def resolve(db):
    db.execute("CREATE TABLE llm_cache (cache_key TEXT PRIMARY KEY, result TEXT, fetched_at TEXT)")
    return lambda **changes: m.resolve(lead(**changes), *m.load_companies(m.build_scoring_db.live_companies()), db)


def test_work_domain_and_its_subdomains(resolve):
    for email in ("a@strongco.example", "A@StrongCo.example ", "a@mail.strongco.example"):
        assert resolve(email=email)["matched_company"] == "Strongco"
    assert resolve(email="a@notstrongco.example")["method"] == "unknown_domain"


@pytest.mark.parametrize("email", ["", None, "not an email", "@", "a@"])
def test_broken_email_does_not_crash(resolve, email):
    assert resolve(email=email)["matched_company"] == "UNRESOLVABLE"


def test_personal_email_uses_the_company_field_then_the_message(resolve):
    assert resolve(email="a@gmail.com", company="Strongco Inc.")["matched_company"] == "Strongco"
    assert resolve(email="a@gmail.com", message="I work at Strongco btw")["matched_company"] == "Strongco"


@pytest.mark.parametrize("domain,personal", [
    ("gmail.com", True), ("nyu.edu", True), ("ox.ac.uk", True), ("unimelb.edu.au", True), ("strongco.example", False),
    ("education.com", False)])
def test_personal_and_university_domains(domain, personal):
    assert m.is_personal(domain) is personal


def test_competitor_is_known_by_domain_even_when_not_on_file(resolve):
    assert resolve(email="a@ramp.com")["is_competitor"]
    row = resolve(email="a@eu.coupa.com")
    assert row["is_competitor"] and row["method"] == "competitor_domain"


TIE = {"email": "a@gmail.com", "company": "Bolt", "country": "Estonia"}


def test_a_tie_stays_ambiguous_without_a_model(resolve, monkeypatch):
    monkeypatch.setattr(llm_backends, "call_llm", lambda *a: None)
    row = resolve(**TIE)
    assert row["matched_company"] == "AMBIGUOUS" and row["flagged"]


@pytest.mark.parametrize("reply,expected", [
    ({"match": "Bolt (Estonia)", "sure": True}, "Bolt (Estonia)"),
    ({"match": "Bolt (Estonia)", "sure": False}, "AMBIGUOUS"),
    ({"match": "Strongco", "sure": True}, "AMBIGUOUS"),   # a real company, but not one of the two offered
    ({"match": None, "sure": False}, "AMBIGUOUS")])
def test_model_may_only_pick_from_the_tie(resolve, monkeypatch, reply, expected):
    monkeypatch.setattr(llm_backends, "call_llm", lambda *a: reply)
    assert resolve(**TIE)["matched_company"] == expected


def test_companies_found_live_are_used(resolve):
    with enrich_unknown.open_store() as store:
        store.execute("INSERT INTO live_companies (domain, company) VALUES ('new.example', ?)",
                      (json.dumps({"company_name": "Strongco", "domain": "new.example", "is_competitor": "FALSE"}),))
    store.close()
    # Same name as a company on file, so it must not inherit that company's facts.
    assert resolve(email="a@new.example")["matched_company"] == "Strongco (new.example)"


def test_shipped_company_file_is_clean():
    rows = paths.read_csv(paths.DATA / "companies_seed.csv")
    assert len({r["company_name"] for r in rows}) == len(rows)
    assert not [r for r in rows if r["domain"] in m.PERSONAL_DOMAINS]
    assert sqlite3.sqlite_version_info >= (3, 35)
