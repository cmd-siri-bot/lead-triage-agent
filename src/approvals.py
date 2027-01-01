"""The approval queue: reply drafts waiting for a person, and what that person decided.

Nothing in this repo sends a message. Approving records who approved which words, and
`export` writes the approved ones to a CSV your CRM or mail tool can import.

    python src/approvals.py list
    python src/approvals.py show 3
    python src/approvals.py approve 3 --by sam
    python src/approvals.py approve 3 --by sam --text-file edited.txt
    python src/approvals.py reject 3 --by sam --note "already a customer"
    python src/approvals.py export
"""

import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import paths

DB = paths.RUN / "approvals.db"  # its own file, so rebuilding the scoring tables never touches a decision

# pending        the draft passed every check and waits for a yes or no
# needs_writing  the draft failed its checks: the rep gets the dossier and the reason, never the text
OPEN = ("pending", "needs_writing")


class CannotDecide(ValueError):
    pass


def connect(path=None) -> sqlite3.Connection:
    db = sqlite3.connect(path or DB)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS replies (
        id INTEGER PRIMARY KEY, lead_key TEXT UNIQUE, lead_id TEXT, name TEXT, email TEXT, title TEXT, company TEXT,
        tier TEXT, score INTEGER, queue TEXT, message TEXT, draft TEXT, problems TEXT, angle TEXT, dossier_path TEXT,
        status TEXT NOT NULL CHECK (status IN ('pending', 'needs_writing', 'approved', 'rejected')),
        final_text TEXT, decided_by TEXT, decided_at TEXT, note TEXT, slack_channel TEXT, slack_ts TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    return db


def add(db, reply: dict) -> int | None:
    """Queues a reply. A lead that is already queued or decided is left alone, and None comes back."""
    reply = reply | {"status": "pending" if reply.get("draft") else "needs_writing"}
    cur = db.execute(f"INSERT OR IGNORE INTO replies ({', '.join(reply)}) VALUES ({', '.join('?' * len(reply))})",
                     list(reply.values()))
    db.commit()
    return cur.lastrowid if cur.rowcount else None


def get(db, reply_id: int) -> dict:
    row = db.execute("SELECT * FROM replies WHERE id = ?", (reply_id,)).fetchone()
    if not row:
        raise CannotDecide(f"there is no reply {reply_id}")
    return dict(row)


def decide(db, reply_id: int, approve: bool, by: str, text: str | None = None, note: str | None = None) -> dict:
    """Records one decision. The first one stands: a second click, or a second rep, is told so."""
    reply = get(db, reply_id)
    final = (text if text is not None else reply["draft"] or "").strip() if approve else None
    if not (by or "").strip():
        raise CannotDecide("say who is deciding")
    if approve and not final:
        raise CannotDecide("there is no draft to approve, so this one needs your own text")
    changed = db.execute(
        "UPDATE replies SET status = ?, final_text = ?, decided_by = ?, note = ?, decided_at = CURRENT_TIMESTAMP "
        f"WHERE id = ? AND status IN {OPEN}", ("approved" if approve else "rejected", final, by, note, reply_id)).rowcount
    db.commit()
    after = get(db, reply_id)
    if not changed:
        raise CannotDecide(f"reply {reply_id} was already {after['status']} by {after['decided_by']}")
    return after


def waiting(db) -> list[dict]:
    return [dict(r) for r in db.execute(f"SELECT * FROM replies WHERE status IN {OPEN} ORDER BY tier, score DESC, id")]


def show(r: dict) -> str:
    lines = [f"#{r['id']}  {r['name']}, {r['title']} at {r['company']}  ({r['tier']}, score {r['score']}, {r['queue']})",
             f"Status: {r['status']}" + (f" by {r['decided_by']} at {r['decided_at']}" if r["decided_by"] else ""),
             f"\nThey wrote:\n  {r['message']}"]
    if r["angle"]:
        lines.append(f"\nFrom the research: {r['angle']}")
    lines.append(f"Dossier: {r['dossier_path']}")
    if r["final_text"] or r["draft"]:
        lines.append(f"\n{'Approved text' if r['final_text'] else 'Draft'}:\n{r['final_text'] or r['draft']}")
    else:
        lines.append(f"\nNo draft. It failed its checks twice:\n  {r['problems']}")
    return "\n".join(lines)


def export(db, path=None) -> tuple[Path, int]:
    path = path or paths.RUN / "approved_replies.csv"
    rows = [dict(r) for r in db.execute("SELECT * FROM replies WHERE status = 'approved' ORDER BY decided_at, id")]
    paths.write_csv(path, ["lead_id", "name", "email", "company", "queue", "final_text", "decided_by", "decided_at"], rows)
    return path, len(rows)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="what is waiting")
    sub.add_parser("export", help="write approved replies to a CSV")
    for name in ("show", "approve", "reject"):
        p = sub.add_parser(name)
        p.add_argument("id", type=int)
        if name != "show":
            p.add_argument("--by", required=True, help="who is deciding")
            p.add_argument("--note")
        if name == "approve":
            p.add_argument("--text-file", help="use this text in place of the draft")
    args = ap.parse_args(argv)
    with closing(connect()) as db:
        try:
            if args.command == "list":
                rows = waiting(db)
                for r in rows:
                    print(f"#{r['id']:<4} {r['tier']}  {r['score']:>3}  {r['company']:<22} {r['name']:<24} {r['status']}")
                print(f"{len(rows)} waiting")
            elif args.command == "export":
                path, n = export(db)
                print(f"{n} approved replies written to {path}")
            elif args.command == "show":
                print(show(get(db, args.id)))
            else:
                text = Path(args.text_file).read_text(encoding="utf-8") if getattr(args, "text_file", None) else None
                r = decide(db, args.id, args.command == "approve", args.by, text, args.note)
                print(f"#{r['id']} {r['status']} by {r['decided_by']}. Nothing was sent.")
        except CannotDecide as e:
            print(f"Not done: {e}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
