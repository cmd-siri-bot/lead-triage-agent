import csv
import json
import types

import pytest
from conftest import LEAD, lead

import llm_backends
import paths
import spend
import triage as cli


@pytest.fixture
def data(tmp_path):
    folder = tmp_path / "data"
    folder.mkdir()
    (folder / "enrichment.db").write_bytes(b"companies")
    (folder / "leads.csv").write_text("the evaluation set")
    return folder


def leads_file(tmp_path, rows, encoding="utf-8", fields=None):
    path = tmp_path / "october.csv"
    with open(path, "w", newline="", encoding=encoding) as f:
        w = csv.DictWriter(f, fieldnames=fields or list(LEAD), extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return path


def test_your_leads_never_overwrite_the_evaluation_set(tmp_path, data):
    """It used to copy your file over data/leads.csv."""
    run = cli.prepare_run(leads_file(tmp_path, [lead()]), tmp_path / "runs", data)
    assert run == tmp_path / "runs" / "october" and not (run / "labels.csv").exists()
    assert (data / "leads.csv").read_text() == "the evaluation set"


def test_excel_files_and_extra_columns_are_fine(tmp_path, data):
    path = leads_file(tmp_path, [lead(utm="x")], "utf-8-sig", ["utm", *LEAD])
    assert paths.read_csv(cli.prepare_run(path, tmp_path / "runs", data) / "leads.csv")[0] == LEAD


@pytest.mark.parametrize("rows,fields,why", [
    ([lead()], ["lead_id", "email"], "missing column"), ([lead(), lead()], None, "own lead_id"), ([], None, "at least one")])
def test_bad_files_are_refused_with_a_reason(tmp_path, data, rows, fields, why):
    with pytest.raises(SystemExit, match=why):
        cli.prepare_run(leads_file(tmp_path, rows, fields=fields), tmp_path / "runs", data)


def usage(**k):
    return types.SimpleNamespace(**{"input_tokens": 1000, "output_tokens": 100, **k})


def fake_claude(monkeypatch, *replies):
    queue, asked = list(replies), []

    def create(**k):
        asked.append(k)
        stop, text = queue.pop(0)
        return types.SimpleNamespace(stop_reason=stop, usage=usage(), content=[types.SimpleNamespace(type="text", text=text)])
    monkeypatch.setattr(llm_backends, "_client", types.SimpleNamespace(messages=types.SimpleNamespace(create=create)))
    monkeypatch.setattr(llm_backends, "ledger", spend.Ledger(1.0))
    return asked


SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"], "additionalProperties": False}


def claude():
    return llm_backends._anthropic("s", "u", SCHEMA, "test", None, 1000)


def test_claude_returns_checked_json_and_the_cost_is_recorded(monkeypatch):
    asked = fake_claude(monkeypatch, ("end_turn", json.dumps({"a": "b"})))
    assert claude() == {"a": "b"} and asked[0]["output_config"]["format"]["schema"] == SCHEMA
    assert llm_backends.ledger.spent() == pytest.approx(1000 * 0.10e-6 + 100 * 0.50e-6)


def test_cut_off_answer_is_retried_with_room_and_never_parsed(monkeypatch):
    asked = fake_claude(monkeypatch, ("max_tokens", '{"a": "b'), ("end_turn", '{"a": "b"}'))
    assert claude() == {"a": "b"} and asked[1]["max_tokens"] == 2000


def test_refusal_is_an_error_not_an_answer(monkeypatch):
    fake_claude(monkeypatch, ("refusal", "{}"))
    with pytest.raises(RuntimeError, match="refusal"):
        claude()


def test_a_call_that_could_cross_the_ceiling_is_never_sent(monkeypatch):
    asked = fake_claude(monkeypatch)
    monkeypatch.setattr(llm_backends, "ledger", spend.Ledger(0.0001))
    with pytest.raises(spend.BudgetExceeded):
        claude()
    assert asked == []
