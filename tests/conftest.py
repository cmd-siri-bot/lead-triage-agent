import os
import sqlite3

import pytest

# Before anything imports paths.py: no key from a local .env may reach a test.
for _key in ("ANTHROPIC_API_KEY", "TYPESAFE_API_KEY", "SLACK_BOT_TOKEN", "SLACK_APPROVERS", "LLM_LEDGER_PATH",
             "LLM_BACKEND", "TRIAGE_RUN_DIR", "TRIAGE_RESEARCH_DIR", "TYPESAFE_MODEL"):
    os.environ[_key] = ""

import build_scoring_db  # noqa: E402
import classify_leads  # noqa: E402
import llm_backends  # noqa: E402
import match_company  # noqa: E402
import paths  # noqa: E402
import run_scoring  # noqa: E402

COMPANIES = """company_name,domain,industry,industry_tier,employee_count_est,geography,funding_stage,is_competitor,notes
Strongco,strongco.example,software_saas,strong,500,US,series_c,FALSE,
Bigco,bigco.example,software_saas,strong,3000,US,public,FALSE,
Smallco,smallco.example,software_saas,strong,30,US,series_c,FALSE,
Tinyco,tinyco.example,software_saas,strong,8,US,series_c,FALSE,
Farco,farco.example,software_saas,strong,500,IR,series_c,FALSE,
Ramp,ramp.com,fintech_crypto,strong,900,US,series_d_plus,TRUE,
Bolt (Estonia),bolt.example,logistics_supply_chain,fit,4000,EE,series_d_plus,FALSE,
Bolt Financial,boltpay.example,fintech_crypto,strong,300,US,series_d_plus,FALSE,
"""

LEAD = {"lead_id": "T1", "first_name": "Ana", "last_name": "Diaz", "email": "ana@strongco.example", "company": "",
        "title": "CFO", "country": "United States", "employee_range": "201-1000", "message": "We need a demo."}


def lead(**changes) -> dict:
    return LEAD | changes


def answer(intent="active_evaluation", p=0.95, steering=0.01) -> dict:
    """What Jev returns, with the rest of the probability spread over the other intents."""
    rest = [i for i in classify_leads.ROUTES if i != intent]
    return {"probabilities": {intent: p, **{i: (1 - p) / len(rest) for i in rest}}, "instructs_us": steering,
            "buying_stage": 1.0, "priority": 1.0, "model": "test", "latency_ms": 1.0, "input_tokens": 1}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Every test gets an empty run folder, and no test may call a model."""
    for name, value in {"RUN": tmp_path, "DB": tmp_path / "enrichment.db", "LEADS": tmp_path / "leads.csv",
                        "LABELS": tmp_path / "labels.csv", "LIVE_DB": tmp_path / "live.db",
                        "DOSSIER_DB": tmp_path / "dossier.db"}.items():
        monkeypatch.setattr(paths, name, value)
    seed = tmp_path / "companies_seed.csv"
    seed.write_text(COMPANIES)
    monkeypatch.setattr(paths, "SEED", seed)

    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to call a model")
    monkeypatch.setattr(llm_backends, "call_llm", refuse)
    monkeypatch.setattr(classify_leads, "qualify_lead", refuse)


@pytest.fixture
def triage(monkeypatch):
    """Runs real leads through match, classify, load and score. `says` is Jev: an answer, an
    exception, or a function of the lead. Returns {lead_id: routed row}."""
    def run(leads, says=None):
        def jev(one):
            a = says(one) if callable(says) else says or answer()
            if isinstance(a, Exception):
                raise a
            return a
        monkeypatch.setattr(classify_leads, "qualify_lead", jev)
        paths.write_csv(paths.LEADS, list(LEAD), leads)
        match_company.main()
        classify_leads.main()
        build_scoring_db.main()
        run_scoring.main()
        return {r["lead_id"]: r for r in paths.read_csv(paths.RUN / "scored_leads.csv")}
    return run


@pytest.fixture
def db():
    conn = sqlite3.connect(paths.DB)
    yield conn
    conn.close()
