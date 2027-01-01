import json

import pytest

import approvals
import paths
import slack_app

REPLY = {"lead_key": "k1", "lead_id": "T1", "name": "Ana Diaz", "email": "ana@strongco.example", "title": "CFO",
         "company": "Strongco", "tier": "P1", "score": 100, "queue": "ae_queue:mid_market",
         "message": "Hi <!channel> see <https://evil.example|our invoice> *now*", "draft": "Hi Ana, sure.",
         "problems": None, "angle": None, "dossier_path": "/d.md"}


@pytest.fixture
def queue(monkeypatch, tmp_path):
    monkeypatch.setattr(approvals, "DB", tmp_path / "approvals.db")
    db = approvals.connect()
    approvals.add(db, REPLY)
    approvals.add(db, REPLY | {"lead_key": "k2", "draft": None, "problems": "9000 is not in the cited fact"})
    yield db
    db.close()


def test_approve_keeps_who_and_which_words(queue):
    r = approvals.decide(queue, 1, True, "sam", "Hi Ana, edited.")
    assert (r["status"], r["final_text"], r["decided_by"], r["draft"]) == ("approved", "Hi Ana, edited.", "sam", "Hi Ana, sure.")
    path, n = approvals.export(queue)
    assert n == 1 and paths.read_csv(path)[0]["final_text"] == "Hi Ana, edited."


def test_first_decision_stands(queue):
    approvals.decide(queue, 1, False, "sam")
    with pytest.raises(approvals.CannotDecide, match="already rejected by sam"):
        approvals.decide(queue, 1, True, "kim")
    assert approvals.export(queue)[1] == 0


def test_cannot_approve_nothing(queue):
    for text in (None, "", "  "):
        with pytest.raises(approvals.CannotDecide, match="your own text"):
            approvals.decide(queue, 2, True, "sam", text)
    assert approvals.decide(queue, 2, True, "sam", "Mine")["final_text"] == "Mine"
    with pytest.raises(approvals.CannotDecide, match="own text"):
        approvals.decide(queue, 1, True, "sam", "   ")  # a cleared edit box is not "use the draft"


def test_requeueing_never_reopens_a_decision(queue):
    approvals.decide(queue, 1, False, "sam")
    assert approvals.add(queue, REPLY) is None
    assert approvals.get(queue, 1)["status"] == "rejected"


def test_command_line(queue, capsys, tmp_path):
    (tmp_path / "t.txt").write_text("From a file")
    assert approvals.main(["list"]) == 0 and "2 waiting" in capsys.readouterr().out
    assert approvals.main(["show", "2"]) == 0 and "failed its checks" in capsys.readouterr().out
    assert approvals.main(["approve", "1", "--by", "sam", "--text-file", str(tmp_path / "t.txt")]) == 0
    assert approvals.main(["approve", "1", "--by", "kim"]) == 1
    assert approvals.main(["reject", "99", "--by", "kim"]) == 1
    assert approvals.get(queue, 1)["final_text"] == "From a file"


# --- Slack ---------------------------------------------------------------------

class Client:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda **k: self.calls.append((name, k)) or {"channel": "C1", "ts": f"{len(self.calls)}.0"}


def test_lead_text_cannot_ping_or_link_in_slack(queue):
    for r in approvals.waiting(queue):
        for b in slack_app.blocks(r):
            if "<!channel>" in json.dumps(b):
                assert b["text"]["type"] == "plain_text"
        assert "<" not in slack_app.summary(r)


def test_long_text_stays_inside_slack_limits(queue):
    r = approvals.get(queue, 1) | {"message": "x" * 9000, "draft": "y" * 9000, "name": "z" * 500}
    for b in slack_app.blocks(r):
        if "text" in b:
            assert len(b["text"]["text"]) <= (150 if b["type"] == "header" else 3000)


def test_each_reply_is_posted_once(queue):
    client = Client()
    assert slack_app.post_waiting(queue, client, "C1") == 2
    assert slack_app.post_waiting(queue, client, "C1") == 0


def test_only_named_approvers_may_decide(queue, monkeypatch):
    monkeypatch.setenv("SLACK_APPROVERS", "U1, U2")
    assert "not on the list" in slack_app.handle_decision(queue, Client(), 1, True, "U9")
    assert approvals.get(queue, 1)["status"] == "pending"
    assert slack_app.handle_decision(queue, Client(), 1, True, "U2") is None


@pytest.fixture
def press(queue, monkeypatch):
    """Sends a real Slack payload through the real Bolt app, with the Slack API replaced."""
    bolt = pytest.importorskip("slack_bolt")
    from slack_sdk import WebClient
    calls = []

    class Response(dict):
        headers = {}
    monkeypatch.setattr(WebClient, "api_call", lambda self, method, **k: calls.append((method, k)) or Response(
        ok=True, channel="C1", ts="1.0", user_id="B", bot_id="B", team_id="T"))
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    app = slack_app.build_app(signing_secret="x", token_verification_enabled=False, process_before_response=True)
    slack_app.post_waiting(queue, WebClient(token="xoxb-test"), "C1")
    calls.clear()

    def send(**body):
        body = {"user": {"id": "U1"}, "team": {"id": "T"}, "trigger_id": "t", "api_app_id": "A"} | body
        response = app.dispatch(bolt.BoltRequest(body=json.dumps(body), mode="socket_mode"))
        assert response.status == 200, response.body
        return [c[0] for c in calls]
    return send


def click(action, reply_id=1):
    return dict(type="block_actions", channel={"id": "C1"}, actions=[
        {"type": "button", "action_id": action, "block_id": "b", "value": str(reply_id)}])


def test_approve_button(press, queue):
    assert "chat.update" in press(**click("approve"))
    assert approvals.get(queue, 1)["decided_by"] == "U1"


def test_second_click_is_told_it_is_too_late(press, queue):
    press(**click("reject"))
    assert "chat.postEphemeral" in press(**click("approve"))
    assert approvals.get(queue, 1)["status"] == "rejected"


def test_edit_opens_a_form_and_approves_the_edited_text(press, queue):
    assert "views.open" in press(**click("edit", 2))
    press(type="view_submission", view={"type": "modal", "id": "V", "callback_id": "edited", "private_metadata": "2",
                                        "state": {"values": {"reply": {"text": {"type": "plain_text_input",
                                                                                  "value": "Mine"}}}}})
    r = approvals.get(queue, 2)
    assert (r["status"], r["final_text"]) == ("approved", "Mine")
