import pytest
from conftest import lead

import enrich_companies
import generate_briefs as g
import llm_backends
import paths

BRIEF = {"why_it_matters": "They process 2,000 invoices a month.", "first_touch": "Offer a demo.",
         "open_questions": ["Which ERP?", "Who decides?"]}


@pytest.fixture
def brief(triage, db, monkeypatch):
    """Scores one P1 lead, lets the 'model' return the given briefs, and runs the real script."""
    def run(*replies, leads=None):
        triage(leads or [lead(message="We do 2,000 invoices a month and need a demo.")])
        db.execute("CREATE TABLE enrichments (domain TEXT, site_description TEXT, wiki_extract TEXT, "
                   "sec_revenue_usd INTEGER, sec_revenue_fy TEXT)")
        db.execute("INSERT INTO enrichments VALUES ('strongco.example', 'Invoices for dentists', NULL, 2296000000, "
                   "'ending 2025-12-31')")
        db.commit()
        prompts, queue = [], list(replies)
        monkeypatch.setattr(llm_backends, "call_llm", lambda system, user, schema, purpose: (
            prompts.append(user), queue.pop(0))[1])
        g.main()
        return prompts, paths.read_csv(paths.RUN / "triage_briefs.csv")
    return run


def test_brief_is_written_from_facts(brief):
    prompts, rows = brief(BRIEF)
    assert rows[0]["why_it_matters"] == BRIEF["why_it_matters"] and "Ask:" in (paths.RUN / "triage_briefs.md").read_text()
    assert "Invoices for dentists" in prompts[0] and "$2.3 billion" in prompts[0] and "Wikipedia: not known" in prompts[0]


def test_invented_number_is_sent_back_then_dropped(brief):
    bad = BRIEF | {"why_it_matters": "They process 9,000 invoices a month."}
    prompts, rows = brief(bad, BRIEF)
    assert "9000 is not in the facts" in prompts[1] and len(rows) == 1


def test_brief_that_fails_twice_is_not_shown(brief):
    bad = BRIEF | {"why_it_matters": "They process 9,000 invoices a month."}
    assert brief(bad, bad)[1] == []


def test_the_model_knows_who_is_selling():
    """Around 50 of the old briefs pitched the prospect's own product back to them."""
    assert "sales rep at Meridian Software" in g.system_prompt() and "never the other way round" in g.system_prompt()


def test_identical_leads_cost_one_call(brief):
    message = "We do 2,000 invoices a month and need a demo."
    prompts, rows = brief(BRIEF, leads=[lead(message=message), lead(lead_id="T2", message=message)])
    assert len(prompts) == 1 and len(rows) == 2


@pytest.mark.parametrize("description,extract,ok", [
    ("American software company", "", True), ("Online collaborative vector graphics editor", "", True),
    ("Postures in hatha yoga and modern yoga practice", "", False), ("Larva of a butterfly or moth", "", False),
    (None, "Acme is an American software company. It sells things.", True),
    (None, "A gong is a percussion instrument. It was sold by a company.", False)])
def test_wikipedia_article_must_be_about_an_organisation(description, extract, ok):
    assert enrich_companies.is_about_an_organisation({"description": description, "extract": extract}) is ok


def revenue(tag_entries, today="2027-01-01"):
    from datetime import date
    facts = {"us-gaap": {tag: {"units": {"USD": [
        {"form": "10-K", "start": s, "end": e, "val": v} for s, e, v in entries]}} for tag, entries in tag_entries.items()}}
    found = enrich_companies.latest_annual_revenue(facts, date.fromisoformat(today))
    return found and found["val"]


def test_newest_revenue_wins_whatever_tag_it_is_under():
    """Microsoft showed 2010 revenue because its first tag stopped there."""
    assert revenue({"Revenues": [("2009-07-01", "2010-06-30", 62)],
                    "RevenueFromContractWithCustomerExcludingAssessedTax": [("2025-07-01", "2026-06-30", 331)]}) == 331


def test_a_quarter_is_not_a_year_and_old_news_is_not_revenue():
    assert revenue({"Revenues": [("2025-01-01", "2025-12-31", 100), ("2026-01-01", "2026-03-31", 30)]}) == 100
    assert revenue({"Revenues": [("2018-01-01", "2018-12-31", 100)]}) is None


def test_sec_filer_is_matched_by_name_or_not_at_all():
    names = {"kohls": "1", "trade desk": "2", "robin markets": "3", "acme bancorp": "4", "acme software": "5"}
    find = lambda n: enrich_companies.find_cik(n, names)  # noqa: E731
    assert (find("Kohl's"), find("The Trade Desk"), find("Robin")) == ("1", "2", "3")
    assert find("Acme") is None and find("Kohler") is None
    assert find("Unity") == "0001810806"  # not Unity Bancorp
