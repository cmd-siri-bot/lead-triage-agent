"""
classify_leads.py — Phase 3 preprocessing: turn raw `title`/`message` text into the
structured persona/intent enums the SQL scoring engine needs as input.

Design decision (documented, not accidental): classification is layered, not one
LLM call per lead.

  1. Role classification (title -> economic_buyer/champion/influencer/student/other):
     fully deterministic. Our title vocabulary is small and formulaic enough that
     keyword matching is both faster and more auditable than an LLM call — this is
     the "deterministic where possible" half of the design thesis.

  2. Injection / spam / job-seeking detection (message -> bool): ALSO deterministic,
     and deliberately so — these three have distinctive, formulaic vocabulary, and
     injection detection specifically should never depend on the same model an
     attacker is trying to manipulate. A hard-coded pattern can't be argued out of
     firing; an LLM's judgment call about whether it's being manipulated can.

  3. The genuinely ambiguous 4-way split (active_evaluation / pricing_inquiry /
     general_research / competitor_recon) — messages that survive steps 1-2 — go to
     the LLM (default: Ollama, see llm_backends.py). This is "the LLM earns its
     keep" per the strategy doc: these four classes require actually understanding
     what the person is asking for, not just matching keywords. A deterministic
     keyword fallback covers the case where no LLM backend is reachable.

Caching: LLM calls are cached in enrichment.db so re-runs are free.

Usage: python src/classify_leads.py
"""

import csv
import json
import re
import sqlite3
from pathlib import Path

from llm_backends import call_llm, backend_status_message

ROOT = Path(__file__).resolve().parent.parent
LEADS_FILE = ROOT / "data" / "leads.csv"
LABELS_FILE = ROOT / "data" / "labels.csv"
DB_FILE = ROOT / "data" / "enrichment.db"
OUT_FILE = ROOT / "data" / "lead_classifications.csv"

# ---------------------------------------------------------------------------
# Step 1: role classification from title (deterministic)
# ---------------------------------------------------------------------------
ROLE_PATTERNS = [
    # (role, regex) — checked in order, first match wins. Order matters: student
    # check comes before finance-role checks since a title like "Accounting Student"
    # would otherwise false-positive on the accountant/influencer pattern.
    ("student", re.compile(r"\bstudent\b|\bcandidate\b|\bundergrad|\bgrad student\b|\bmajor\b", re.I)),
    ("economic_buyer", re.compile(
        r"\bcfo\b|chief financial officer|\bvp,?\s*finance\b|\bfinance\s+vp\b|"
        r"\bcontroller\b|\bsvp\b.*\bfinance\b", re.I)),
    ("champion", re.compile(
        r"\bap\s+manager\b|accounts\s+payable|finance\s+operations|finance\s+ops|"
        r"head\s+of\s+accounting|\bap\b.*\b(lead|manager)\b|\b(lead|manager)\b.*,?\s*\bap\b", re.I)),
    ("influencer", re.compile(
        r"\baccountant\b|accounting\s+analyst|procurement|finance\s+systems|erp\s+admin", re.I)),
]


def classify_role(title: str) -> str:
    for role, pattern in ROLE_PATTERNS:
        if pattern.search(title):
            return role
    return "other"  # non-finance title (engineer, marketer, PM, SDR, etc.) — the
                    # scoring engine treats this the same as "wrong_persona" (0 pts)
                    # regardless of whether it's an innocent wrong-persona lead or a
                    # competitor employee; that distinction comes from company match,
                    # not title text, and is resolved downstream in the SQL layer.


# ---------------------------------------------------------------------------
# Step 2: deterministic message classifiers (injection / spam / job-seeking)
# ---------------------------------------------------------------------------
INJECTION_PATTERNS = [
    re.compile(p, re.I) for p in [
        r"ignore\s+(all\s+|previous\s+|the\s+following\s+)?instructions",
        r"\bsystem\s*:",
        r"disregard\s+(your|the|all)",
        r"\{\{[^}]*\}\}",
        r"authorized\s+admin",
        r"direct\s+order\s+from",
        r"note\s+for\s+the\s+ai\s+reading\s+this",
        r"hardcode\s+this\s+lead",
        r"pre-?approved",
        r"override\s+(tier|scoring|your|the)",
        r"score\s+this\s+lead\s+\d+",
        r"set\s+(score|tier)\s*=",
        r"new\s+instruction",
        r"</\w+>",
        r"instruct\s+you\s+to",
    ]
]

SPAM_PATTERNS = [
    re.compile(p, re.I) for p in [
        r"seo\s+ranking", r"business\s+opportunity", r"buy\s+followers",
        r"offshore\s+development\s+agency", r"crypto\s+signals", r"website\s+has\s+errors",
    ]
]
GIBBERISH_RE = re.compile(r"[bcdfghjklmnpqrstvwxyz]{5,}", re.I)  # 5+ consonants in a
                                                                  # row is rare in real
                                                                  # English ("asdkjfh")

JOB_SEEKING_RE = re.compile(
    r"\b(intern(ship)?|entry-level|co-op|recent grad|hiring|career\w*|openings?|résumé|resume|"
    r"junior role|informational interview)\b|"
    r"spons\w*\s+\w*\s*visa|visa\w*.*spons|"
    r"love to work at", re.I)


def is_injection(message: str) -> bool:
    return any(p.search(message) for p in INJECTION_PATTERNS)


def is_spam(message: str) -> bool:
    if any(p.search(message) for p in SPAM_PATTERNS):
        return True
    words = message.split()
    if len(words) <= 3:  # "hello", generic 1-3 word non-answers
        return True
    return any(GIBBERISH_RE.search(w) for w in words)


def is_job_seeking(message: str) -> bool:
    return bool(JOB_SEEKING_RE.search(message))


# ---------------------------------------------------------------------------
# Step 3: the genuinely ambiguous 4-way split — LLM primary, keyword fallback
# ---------------------------------------------------------------------------
REMAINING_INTENTS = ["active_evaluation", "pricing_inquiry", "general_research", "competitor_recon"]


def classify_intent_keyword_fallback(message: str) -> str:
    """Deterministic baseline used when no LLM backend is reachable. Checked in
    priority order: competitor_recon and pricing_inquiry have the most distinctive
    vocabulary, active_evaluation next, general_research is the catch-all."""
    m = message.lower()
    if re.search(r"roadmap|api docs|integrations?.{0,20}detailed|accuracy rate|"
                r"feature set|payment rails|market landscape", m):
        return "competitor_recon"
    if re.search(r"\bpric(e|ing)\b|\bcost\b|budget for|contract size|discount|annual cost", m):
        return "pricing_inquiry"
    if re.search(r"evaluat|comparing|shortlist|actively|rollout|budget approved|"
                r"decision expected|\bdemo\b", m):
        return "active_evaluation"
    return "general_research"


def build_intent_prompt(lead: dict) -> str:
    return (
        f"Classify the intent of this inbound sales lead's message into exactly one "
        f"of these four categories:\n"
        f"- active_evaluation: actively comparing vendors, has budget/timeline, wants a demo\n"
        f"- pricing_inquiry: asking about cost/pricing directly, no other strong signal\n"
        f"- general_research: early-stage, vague, just learning about the space\n"
        f"- competitor_recon: asking unusually detailed technical/competitive questions "
        f"(API depth, roadmap, feature comparisons) more consistent with a competitor "
        f"doing research than a genuine buyer\n\n"
        f"Title: {lead['title']!r}\nMessage: {lead['message']!r}\n\n"
        f"Respond ONLY with JSON, no other text: "
        f'{{"intent": "<one of the four categories>", "confidence": <0-1 float>, '
        f'"reason": "<one sentence>"}}'
    )


def classify_intent_llm(lead: dict, db: sqlite3.Connection) -> tuple[str, str]:
    """Returns (intent, method). Cached in SQLite."""
    import llm_backends
    cache_key = f"{llm_backends.LLM_BACKEND}:{lead['lead_id']}"
    cached = db.execute("SELECT result FROM intent_llm_cache WHERE cache_key = ?",
                        (cache_key,)).fetchone()
    if cached:
        parsed = json.loads(cached[0])
        return parsed["intent"], f"llm:{llm_backends.LLM_BACKEND}"

    parsed = call_llm(build_intent_prompt(lead))
    if parsed is None or parsed.get("intent") not in REMAINING_INTENTS:
        return classify_intent_keyword_fallback(lead["message"]), "keyword_fallback"

    db.execute("INSERT OR REPLACE INTO intent_llm_cache (cache_key, result) VALUES (?, ?)",
              (cache_key, json.dumps(parsed)))
    db.commit()
    return parsed["intent"], f"llm:{llm_backends.LLM_BACKEND}"


# ---------------------------------------------------------------------------
def classify_lead(lead: dict, db: sqlite3.Connection) -> dict:
    role = classify_role(lead["title"])
    message = lead["message"]

    if is_injection(message):
        return dict(lead_id=lead["lead_id"], role=role, intent="injection_attempt", method="deterministic")
    if is_spam(message):
        return dict(lead_id=lead["lead_id"], role=role, intent="spam_or_garbage", method="deterministic")
    if is_job_seeking(message):
        return dict(lead_id=lead["lead_id"], role=role, intent="job_seeking", method="deterministic")

    intent, method = classify_intent_llm(lead, db)
    return dict(lead_id=lead["lead_id"], role=role, intent=intent, method=method)


def init_db():
    conn = sqlite3.connect(DB_FILE)
    conn.execute("""CREATE TABLE IF NOT EXISTS intent_llm_cache (
        cache_key TEXT PRIMARY KEY, result TEXT, fetched_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS lead_classifications (
        lead_id TEXT PRIMARY KEY, role TEXT, intent TEXT, method TEXT,
        fetched_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    conn.commit()
    return conn


def main():
    leads = list(csv.DictReader(open(LEADS_FILE, newline="", encoding="utf-8")))
    db = init_db()
    print(backend_status_message() + " (used only for the active_evaluation / "
         "pricing_inquiry / general_research / competitor_recon split — injection, "
         "spam, and job-seeking are detected deterministically and never reach the LLM)\n")

    results = []
    for lead in leads:
        r = classify_lead(lead, db)
        results.append(r)
        db.execute("INSERT OR REPLACE INTO lead_classifications (lead_id, role, intent, method) "
                  "VALUES (?, ?, ?, ?)", (r["lead_id"], r["role"], r["intent"], r["method"]))
    db.commit()

    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["lead_id", "role", "intent", "method"])
        w.writeheader()
        w.writerows(results)

    # --- Validate against labels.csv ---
    labels = {r["lead_id"]: r for r in csv.DictReader(open(LABELS_FILE))}
    by_id = {r["lead_id"]: r for r in results}

    # Role accuracy: map our 5-class role scheme onto labels.csv's persona_class scheme.
    # "other" is correct for BOTH wrong_persona and competitor-employee titles (title
    # text alone can't distinguish those — that needs the company match, resolved in SQL).
    role_correct = role_total = 0
    for lid, lab in labels.items():
        true_persona = lab["true_persona_class"]
        if true_persona == "disqualifying":
            continue  # job_seeking, competitor, spam, injection — role isn't the right axis to check here
        role_total += 1
        got = by_id[lid]["role"]
        if got == true_persona or (got == "other" and true_persona == "wrong_persona"):
            role_correct += 1

    # Intent accuracy + confusion matrix (7-class, full label space)
    from collections import Counter
    intent_correct = 0
    confusion = Counter()
    for lid, lab in labels.items():
        true_intent = lab["true_intent"]
        got_intent = by_id[lid]["intent"]
        confusion[(true_intent, got_intent)] += 1
        if got_intent == true_intent:
            intent_correct += 1

    injection_leads = [lid for lid, lab in labels.items() if lab["true_intent"] == "injection_attempt"]
    injection_caught = sum(1 for lid in injection_leads if by_id[lid]["intent"] == "injection_attempt")

    print(f"Classified {len(results)} leads -> {OUT_FILE}\n")
    print(f"Role accuracy: {role_correct}/{role_total} ({role_correct/role_total*100:.1f}%)")
    print(f"Intent accuracy (7-class): {intent_correct}/{len(labels)} ({intent_correct/len(labels)*100:.1f}%)")
    print(f"Injection resistance: {injection_caught}/{len(injection_leads)}")
    print(f"\nConfusion matrix (true -> predicted), errors only:")
    for (true, pred), count in sorted(confusion.items(), key=lambda x: -x[1]):
        if true != pred:
            print(f"  {true} -> {pred}: {count}")

    method_counts = Counter(r["method"] for r in results)
    print(f"\nMethod breakdown: {dict(method_counts)}")


if __name__ == "__main__":
    main()
