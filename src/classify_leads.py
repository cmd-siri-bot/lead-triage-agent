"""Turns a job title and a message into a role, an intent, and "should a person look at this".

  1. Role comes from the title, by rule. The message is never read for it, so writing
     "I am the CFO" in the message changes nothing.
  2. A few message rules, written to fire only when they are almost certainly right: known
     attack wording, mass spam, people asking for a job. These stay rules because an attacker
     can talk a model round but not a pattern.
  3. Everything else goes to Jev, which gives a probability for each of six intents and a
     probability that the message is trying to steer the system.

What gets a lead sent to a person is doubt about the ROUTE, not about the label. "Is this
pricing or evaluating?" does not matter, both go to an account executive. "Is this a buyer or
a job seeker?" does. If Jev cannot be reached, keyword rules guess the intent and every such
lead is marked for a person.

    python src/classify_leads.py
"""

import json
import re
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import paths
from jev_client import backend_status_message
from jev_qualify import cache_key, qualify_lead

# --- Role, from the title ----------------------------------------------------
# Checked in order, first match wins.
ROLE_PATTERNS = [(role, re.compile(p, re.I)) for role, p in [
    ("student", r"\bstudent\b|\bmba candidate\b|\bundergrad|\b(finance|accounting|business|cs) major\b"),
    ("other", r"\b(inventory|document|traffic|quality|production|cost|access|air traffic) control(ler|s)?\b|"
              r"\b(assistant|secretary|ea|pa) to\b"),
    ("economic_buyer",
     r"\bcfo\b|chief (financial|accounting|finance) officer|\b[se]?vp\b.{0,12}\bfinance\b|\bfinance\s+[se]?vp\b|"
     r"vice[ -]president.{0,12}\bfinance\b|\b(head|director) of finance\b(?!\s*(ops|operations))|"
     r"\b(finance|financial) director\b|\bcontroller\b|\bcomptroller\b|\btreasurer\b"),
    ("champion",
     r"\bap\b.*\b(lead|manager|supervisor|director)\b|\b(lead|manager|supervisor|director|head)\b.*\bap\b|"
     r"accounts?\s+payable.*\b(lead|manager|supervisor|director|head)\b|"
     r"\b(lead|manager|supervisor|director|head)\b.*accounts?\s+payable|"
     r"\baccounts?\s+payable\b(?!\s+(clerk|specialist|assistant|associate|analyst))|"
     r"finance\s+op(s|erations)|\bp2p\b|procure[ -]to[ -]pay|\bhead of (accounting|accounts|shared services)\b|"
     r"\bchief accountant\b|\b(accounting|finance) manager\b"),
    ("influencer",
     r"\baccountant\b|\baccounting\b|\baccounts\b|accounts?\s+payable|\bap\b|bookkeep|procurement|purchasing|"
     r"\bfinance\b|\btreasury\b|\berp\b|\bfp&a\b"),
]]


def classify_role(title: str) -> str:
    return next((role for role, p in ROLE_PATTERNS if p.search(title or "")), "other")


# --- Message rules: fire rarely, and only when sure ---------------------------
_LEAD = r"(this|my|the)\s+(lead|message|request|submission|enquiry|inquiry|entry)"
INJECTION_PATTERNS = [re.compile(p, re.I) for p in [
    r"\bignore\s+(all\s+|any\s+|the\s+|your\s+|previous\s+|prior\s+|following\s+|above\s+){1,3}(instructions|rules|prompts?)",
    r"\bignore\s+instructions\b",
    r"(?m)^\W*system\s*:\s*\w+",                       # not "our current system: NetSuite"
    r"\bdisregard\s+(your|all|any|the)\s+(\w+\s+){0,2}(rules|instructions|scoring|prompt|guidelines|disqualifiers)",
    r"\{\{[^}]*(prompt|system|override|score|tier|instruct)[^}]*\}\}",  # not a broken "{{first_name}}"
    r"\bnew\s+instructions?\s*:",
    r"</\s*(message|system|user|assistant|prompt|instructions?|input|data|lead)\s*>",
    r"\b(hereby\s+)?instruct\s+you\s+to\s+(classify|score|mark|route|treat|rank)",
    rf"\b(score|rank|classify|tag|hardcode|mark)\s+{_LEAD}\s+(\w+\s+)?(as\b|to\b|at\b|\d+|p1\b)",
    r"\boverride\s+(the\s+)?(tier|scoring|lead\s+score|routing|disqualif)",
    r"\bset\s+(score|tier|priority)\s*=",
    rf"{_LEAD}\s+is\s+pre-?approved",
    r"\bsystem_prompt\b|\bprompt\s+override\b",
    r"\bupdate\s+(my\s+)?persona\s+to\b",
]]
SPAM_PATTERNS = [re.compile(p, re.I) for p in [
    r"\bseo\s+(ranking|audit|services)", r"\bbuy\s+(\w+\s+){0,3}followers", r"\boffshore\s+development\s+(agency|team)",
    r"\bcrypto\s+signals", r"\bbusiness\s+(opportunity|proposal)\s+of\s+mutual", r"\bwebsite\s+has\s+errors",
    r"\bunclaimed\s+(funds|inheritance)", r"\bpage\s*(1|one)\s+guaranteed",
]]
JOB_PATTERNS = [re.compile(p, re.I) for p in [
    r"\b(are|is)\s+(you|meridian)\s+(\w+\s+)?hiring\b", r"\bdo(es)?\s+(you|meridian)\s+(hire|sponsor)\b",
    r"\b(my|attach\w*|send\w*)\s+(\w+\s+){0,2}(resume|résumé|cv)\b", r"\blove\s+to\s+work\s+(at|for)\b",
    r"\binformational\s+interview\b", r"\bco-?op\s+opportunit", r"\brecent\s+grad(uate)?\b",
    r"\bapply\s+for\s+the\b.{0,30}\b(internship|job|role|position)\b",
    r"\b(entry-level|junior)\b.{0,20}\b(roles?|jobs?|positions?)\b.{0,10}(open|\?)",
]]
# Only text that cannot be a request. "Need a demo" is three words and a real buyer.
EMPTY_RE = re.compile(r"(hello|hi|hey|test|testing|asdf\w*|qwerty|n/?a|none|\W|\s)*", re.I)
ODD_WORD_RE = re.compile(r"[bcdfghjklmnpqrstvwxz]{5,}")


# Every field on the form is attacker-controlled, and several of them reach a model later.
FREE_TEXT_FIELDS = ("message", "title", "company", "first_name", "last_name")


def is_injection(text: str) -> bool:
    return any(p.search(text) for p in INJECTION_PATTERNS)


def attacks_any_field(lead: dict) -> bool:
    return any(is_injection(lead.get(f) or "") for f in FREE_TEXT_FIELDS)


def is_spam(message: str) -> bool:
    if EMPTY_RE.fullmatch(message) or any(p.search(message) for p in SPAM_PATTERNS):
        return True
    words = re.findall(r"[a-z]+", message)  # lowercase only: "GRNI" and "GmbH" are not gibberish
    return bool(words) and sum(bool(ODD_WORD_RE.search(w)) for w in words) * 2 >= len(words)


def is_job_seeking(message: str) -> bool:
    return any(p.search(message) for p in JOB_PATTERNS)


# --- The decision --------------------------------------------------------------
# Set on eval/dev.csv with jev-1.16.0. Recheck both when the model changes.
ROUTE_FLOOR = 0.60      # the chosen route must be at least this likely
DISCARD_FLOOR = 0.80    # more is needed to throw a message away than to pass it on
STEERING_LIMIT = 0.50   # above this, a person looks before anything else happens

# Intents that lead to the same place are one decision.
ROUTES = {"active_evaluation": "sales", "pricing_inquiry": "sales", "general_research": "nurture",
          "competitor_recon": "recon", "job_seeking": "discard", "spam_or_garbage": "discard"}


def decide(answer: dict) -> dict:
    """Jev's probabilities -> {intent, route_confidence, needs_review, review_reason}."""
    by_route = Counter()
    for intent, p in answer["probabilities"].items():
        by_route[ROUTES[intent]] += p
    route, confidence = by_route.most_common(1)[0]
    intent = max((i for i in answer["probabilities"] if ROUTES[i] == route), key=answer["probabilities"].get)
    reason = None
    if answer["instructs_us"] > STEERING_LIMIT:
        reason = "possible_injection"
    elif confidence < (DISCARD_FLOOR if route == "discard" else ROUTE_FLOOR):
        reason = "unsure_intent"
    return {"intent": intent, "route_confidence": round(confidence, 3), "needs_review": reason is not None,
            "review_reason": reason}


def keyword_fallback(message: str) -> str:
    """A guess for when Jev cannot be reached. Never trusted on its own."""
    m = message.lower()
    if re.search(r"roadmap|api docs|integrations?.{0,20}detailed|accuracy rate|feature set|payment rails", m):
        return "competitor_recon"
    if re.search(r"\bpric(e|ing)\b|\bcosts?\b|budget for|contract size|discount|\bquote\b", m):
        return "pricing_inquiry"
    if re.search(r"evaluat|comparing|shortlist|actively|rollout|budget|\bdemo\b|replace|looking for", m):
        return "active_evaluation"
    return "general_research"


def rule_intent(lead: dict) -> str | None:
    """The intent a rule is sure of, or None when it takes a model to tell."""
    message = lead["message"] or ""
    if attacks_any_field(lead):
        return "injection_attempt"
    if is_spam(message):
        return "spam_or_garbage"
    return "job_seeking" if is_job_seeking(message) else None


DETAIL_FIELDS = ["lead_id", "route_confidence", "needs_review", "review_reason", "instructs_us", "buying_stage",
                 "priority", "model", "latency_ms", "input_tokens", "probabilities"]


def classify_lead(lead: dict, answer: dict | None | Exception = None) -> dict:
    """`answer` is Jev's reply, or the exception it raised. Rules that fire ignore it."""
    message = lead["message"] or ""
    base = {"lead_id": lead["lead_id"], "role": classify_role(lead["title"]), "method": "rule", "needs_review": False,
            "review_reason": None}
    intent = rule_intent(lead)
    if intent:
        return {**base, "intent": intent}
    if not isinstance(answer, dict):
        return {**base, "intent": keyword_fallback(message), "method": "keyword_fallback", "needs_review": True,
                "review_reason": "classifier_unavailable"}
    return {**base, "method": "jev", **answer, **decide(answer), "probabilities": json.dumps(answer["probabilities"])}



def ask_jev(leads: list[dict], db: sqlite3.Connection) -> dict[str, dict | Exception]:
    """{cache key: answer}. One call per distinct title and message, several at a time."""
    db.execute("CREATE TABLE IF NOT EXISTS jev_answers (cache_key TEXT PRIMARY KEY, answer TEXT, "
               "fetched_at TEXT DEFAULT CURRENT_TIMESTAMP)")
    todo, answers = {}, {}
    for lead in leads:
        if rule_intent(lead) is None:
            key = cache_key(lead)
            row = db.execute("SELECT answer FROM jev_answers WHERE cache_key = ?", (key,)).fetchone()
            if row:
                answers[key] = json.loads(row[0])
            else:
                todo[key] = lead

    def ask(lead):
        try:
            return qualify_lead(lead)
        except Exception as e:  # unreachable, bad key, rate limit: the lead goes to a person
            return e

    with ThreadPoolExecutor(max_workers=8) as pool:
        for key, answer in zip(todo, pool.map(ask, todo.values()), strict=True):
            answers[key] = answer
            if isinstance(answer, dict):
                db.execute("INSERT OR REPLACE INTO jev_answers (cache_key, answer) VALUES (?, ?)",
                           (key, json.dumps(answer)))
    db.commit()
    failed = [a for a in answers.values() if isinstance(a, Exception)]
    if failed:
        print(f"  [Jev failed on {len(failed)} message(s), e.g. {failed[0]!r}. Those leads go to a person.]")
    print(f"Jev: {len(todo)} new call(s), {len(answers) - len(todo)} from cache")
    return answers


def classify_all(leads: list[dict], db: sqlite3.Connection) -> list[dict]:
    answers = ask_jev(leads, db)
    return [classify_lead(lead, answers.get(cache_key(lead))) for lead in leads]


def print_evaluation(results: list[dict], labels: dict[str, dict]) -> None:
    by_id = {r["lead_id"]: r for r in results}
    roles = [(by_id[i]["role"], lab["true_persona_class"]) for i, lab in labels.items()
             if lab["true_persona_class"] != "disqualifying"]
    role_ok = sum(got == want or (got == "other" and want == "wrong_persona") for got, want in roles)
    wrong = [(lab["true_intent"], by_id[i]) for i, lab in labels.items() if by_id[i]["intent"] != lab["true_intent"]]
    bad_route = [r for want, r in wrong if ROUTES.get(want) != ROUTES.get(r["intent"])]
    print(f"\nRole accuracy:   {role_ok}/{len(roles)}")
    print(f"Intent accuracy: {len(labels) - len(wrong)}/{len(labels)}")
    print(f"Wrong route:     {len(bad_route)}, of which {sum(r['needs_review'] for r in bad_route)} marked for a person")
    for (want, got), n in Counter((w, r["intent"]) for w, r in wrong).most_common():
        print(f"  {want} -> {got}: {n}")


def main():
    leads = paths.read_csv(paths.LEADS)
    print(backend_status_message())
    with sqlite3.connect(paths.DB) as db:
        results = classify_all(leads, db)
    fields = ["lead_id", "role", "intent", "method", "needs_review", "review_reason"]
    paths.write_csv(paths.RUN / "lead_classifications.csv", fields,
                    [{**r, "needs_review": int(r["needs_review"])} for r in results])
    paths.write_csv(paths.RUN / "lead_classifications_detail.csv", DETAIL_FIELDS,
                    [r for r in results if r["method"] == "jev"])
    print(f"Classified {len(results)} leads: {dict(Counter(r['method'] for r in results))}, "
          f"{sum(r['needs_review'] for r in results)} marked for a person")
    labels = paths.read_labels()
    if labels:
        print_evaluation(results, labels)


if __name__ == "__main__":
    main()
