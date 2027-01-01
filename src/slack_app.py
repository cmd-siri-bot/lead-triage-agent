"""The approval queue in Slack: each reply is a message with Approve, Edit and Reject.

    python src/slack_app.py post     put everything waiting into the channel, once each
    python src/slack_app.py serve    listen for the buttons (Socket Mode, no public URL needed)

Needs `pip install slack_bolt` and, in .env, SLACK_BOT_TOKEN (scope chat:write),
SLACK_APP_TOKEN (scope connections:write) and SLACK_CHANNEL (a channel id). SLACK_APPROVERS, a
comma-separated list of member ids, limits who may decide. Approving records the decision.
It does not email the lead.
"""

import argparse
import os
from contextlib import closing

import approvals
import paths  # noqa: F401  (loads .env)


def plain(text: str | None, limit: int = 2900) -> dict:
    """Text a stranger wrote. As plain_text Slack will not read a mention, link or formatting in it."""
    text = (text or "").strip() or "(empty)"
    return {"type": "plain_text", "emoji": False, "text": text if len(text) <= limit else text[:limit - 1] + "…"}


def button(label: str, action: str, reply_id: int, style: str | None = None) -> dict:
    b = {"type": "button", "text": plain(label), "action_id": action, "value": str(reply_id)}
    return b | {"style": style} if style else b


def blocks(r: dict) -> list[dict]:
    def label(text):
        return {"type": "context", "elements": [{"type": "mrkdwn", "text": f"*{text}*"}]}
    out = [{"type": "header", "text": plain(f"{r['tier']}: {r['name']}, {r['company']}", 150)},
           {"type": "section", "text": plain(f"{r['title']}. Score {r['score']}, {r['queue']}.")},
           label("They wrote"), {"type": "section", "text": plain(r["message"])}]
    if r["angle"]:
        out += [label("From the research"), {"type": "section", "text": plain(r["angle"])}]
    if r["status"] in approvals.OPEN:
        if r["draft"]:
            out += [label("Draft reply"), {"type": "section", "text": plain(r["draft"])}]
            actions = [button("Approve", "approve", r["id"], "primary"), button("Edit", "edit", r["id"])]
        else:
            out += [label("No draft: it failed its checks twice"), {"type": "section", "text": plain(r["problems"])}]
            actions = [button("Write a reply", "edit", r["id"], "primary")]
        out.append({"type": "actions", "elements": [*actions, button("Reject", "reject", r["id"], "danger")]})
    else:
        if r["final_text"]:
            out += [label("Approved reply"), {"type": "section", "text": plain(r["final_text"])}]
        out.append({"type": "context", "elements": [
            {"type": "mrkdwn", "text": f"{r['status'].capitalize()} by <@{r['decided_by']}>. Nothing was sent."}]})
    return out


def summary(r: dict) -> str:
    """The notification line. Slack does read markup here, so nothing a lead typed goes in."""
    return f"{r['tier']} lead, reply {r['id']}: {r['status'].replace('_', ' ')}"


def edit_view(r: dict) -> dict:
    return {"type": "modal", "callback_id": "edited", "private_metadata": str(r["id"]),
            "title": plain("Edit the reply"), "submit": plain("Approve this text"), "close": plain("Cancel"),
            "blocks": [{"type": "input", "block_id": "reply", "label": plain("Reply"), "element": {
                "type": "plain_text_input", "action_id": "text", "multiline": True, "max_length": 2900,
                **({"initial_value": r["draft"][:2900]} if r["draft"] else {})}}]}


def post_waiting(db, client, channel: str) -> int:
    posted = 0
    for r in approvals.waiting(db):
        if r["slack_ts"]:
            continue
        sent = client.chat_postMessage(channel=channel, text=summary(r), blocks=blocks(r), unfurl_links=False)
        db.execute("UPDATE replies SET slack_channel = ?, slack_ts = ? WHERE id = ?", (sent["channel"], sent["ts"], r["id"]))
        db.commit()
        posted += 1
    return posted


def may_decide(user_id: str) -> bool:
    allowed = {u.strip() for u in os.environ.get("SLACK_APPROVERS", "").split(",") if u.strip()}
    return not allowed or user_id in allowed


def refresh(db, client, reply_id: int) -> None:
    r = approvals.get(db, reply_id)
    if r["slack_ts"]:
        client.chat_update(channel=r["slack_channel"], ts=r["slack_ts"], text=summary(r), blocks=blocks(r))


def handle_decision(db, client, reply_id: int, approve: bool, user_id: str, text: str | None = None) -> str | None:
    """Records it and redraws the message. Returns what to tell the user when it could not be done."""
    if not may_decide(user_id):
        return "You are not on the list of people who can decide on replies (SLACK_APPROVERS)."
    problem = None
    try:
        approvals.decide(db, reply_id, approve, user_id, text)
    except approvals.CannotDecide as e:
        problem = f"Not done: {e}."
    refresh(db, client, reply_id)
    return problem


def build_app(connect=approvals.connect, **options):
    from slack_bolt import App
    app = App(token=os.environ.get("SLACK_BOT_TOKEN"), **options)

    def tell(client, body, text):
        """Only the person who clicked sees it. A modal has no channel, so there it is a direct message."""
        user, channel = body["user"]["id"], (body.get("channel") or {}).get("id")
        if channel:
            client.chat_postEphemeral(channel=channel, user=user, text=text)
        else:
            client.chat_postMessage(channel=user, text=text)

    def decision(approve):
        def handler(ack, body, client):
            ack()
            with closing(connect()) as db:
                problem = handle_decision(db, client, int(body["actions"][0]["value"]), approve, body["user"]["id"])
            if problem:
                tell(client, body, problem)
        return handler

    app.action("approve")(decision(True))
    app.action("reject")(decision(False))

    @app.action("edit")
    def edit(ack, body, client):
        ack()
        with closing(connect()) as db:
            r = approvals.get(db, int(body["actions"][0]["value"]))
        if may_decide(body["user"]["id"]) and r["status"] in approvals.OPEN:
            client.views_open(trigger_id=body["trigger_id"], view=edit_view(r))
        else:
            tell(client, body, "You cannot edit this reply. It was decided already, or you are not on the approvers list.")

    @app.view("edited")
    def edited(ack, body, client, view):
        ack()
        text = view["state"]["values"]["reply"]["text"]["value"]
        with closing(connect()) as db:
            problem = handle_decision(db, client, int(view["private_metadata"]), True, body["user"]["id"], text)
        if problem:
            tell(client, body, problem)

    return app


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["post", "serve"])
    command = ap.parse_args().command
    needed = ["SLACK_BOT_TOKEN", "SLACK_CHANNEL" if command == "post" else "SLACK_APP_TOKEN"]
    missing = [k for k in needed if not os.environ.get(k)]
    if missing:
        ap.error(f"set {' and '.join(missing)} in .env first")
    if command == "post":
        from slack_sdk import WebClient
        with closing(approvals.connect()) as db:
            n = post_waiting(db, WebClient(token=os.environ["SLACK_BOT_TOKEN"]), os.environ["SLACK_CHANNEL"])
        print(f"Posted {n} replies")
    else:
        from slack_bolt.adapter.socket_mode import SocketModeHandler
        SocketModeHandler(build_app(), os.environ["SLACK_APP_TOKEN"]).start()


if __name__ == "__main__":
    main()
