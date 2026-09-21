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
     TypeSafe AI's Jev (see jev_client.py / jev_qualify.py). This is "the model
     earns its keep" per the strategy doc: these four classes require actually
     understanding what the person is asking for, not just matching keywords.

     As of Phase 5, Jev replaced a free-text Ollama prompt-and-parse step that
     lived here (classify_intent_llm() / build_intent_prompt()). Evaluated against
     the same 400 leads and labels.csv: Jev scored 94.0% (376/400) vs. the old
     Ollama classifier's 93.2% (373/400), with 96% of Jev's own remaining errors
     caught by its own confidence gate before reaching a rep — a capability the
     old classifier never had. Full story, including a first-pass regression and
     its fix, in docs/jev-rebuild-notes.md. If Jev is unreachable (network error,
     bad key, etc.), this falls back to the same deterministic keyword classifier
     that used to cover "no LLM backend reachable" — "cannot resolve" beats
     "guessed wrong or pipeline crashed."

Caching: Jev calls are cached in enrichment.db (jev_cache), keyed off a hash of
the question schema so an edit to the criteria/instructions can never silently
serve a stale cached answer — re-runs are otherwise free.

Usage: python src/classify_leads.py
"""

import csv
import re
import sqlite3
from collections import Counter
from pathlib import Path

from jev_client import backend_status_message
from jev_qualify import INTENT_DESCRIPTIONS, REMAINING_INTENTS, SCHEMA_VERSION, qualify_lead

ROOT = Path(__file__).resolve().parent.parent
LEADS_FILE = ROOT / "data" / "leads.csv"
LABELS_FILE = ROOT / "data" / "labels.csv"
DB_FILE = ROOT / "data" / "enrichment.db"
OUT_FILE = ROOT / "data" / "lead_classifications.csv"
# Jev's diagnostic fields (confidence, buying_stage, priority, tokens, latency)
# live here, not in OUT_FILE — build_scoring_db.py loads lead_classifications.csv
# into a table with a fixed 4-column schema (lead_id, role, intent, method); widening
# that CSV would break the SQL load, and the SQL engine has no use for these fields
# anyway (see "what stays the same" in docs/jev-rebuild-notes.md).
DETAIL_FILE = ROOT / "data" / "lead_classifications_detail.csv"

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
# Step 3: the genuinely ambiguous 4-way split — Jev primary, keyword fallback
# ---------------------------------------------------------------------------
# REMAINING_INTENTS and INTENT_DESCRIPTIONS live in jev_qualify.py, not here —
# jev_qualify.QUESTIONS needs them at import time to build its Choice criteria,
# and classify_leads.py already imports from jev_qualify (SCHEMA_VERSION,
# qualify_lead), so defining them here too would make the two modules import
# each other (a real ImportError, not a style nitpick — this is exactly what
# happened when they were first split this way).

# Below this, intent is genuinely too close a call to route on alone — flag for
# human review instead of trusting the top choice blindly. The old Ollama prompt
# had no equivalent: once a JSON parse succeeded, its "confidence" field was
# whatever number the model felt like writing into its own output, not something
# to route on.
INTENT_CONFIDENCE_FLOOR = 0.6


def classify_intent_keyword_fallback(message: str) -> str:
    """Deterministic baseline used when Jev is unreachable. Checked in priority
    order: competitor_recon and pricing_inquiry have the most distinctive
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


def classify_intent_jev(lead: dict, db: sqlite3.Connection) -> dict:
    """Returns a dict of intent + diagnostic fields. Cached in SQLite, keyed off
    SCHEMA_VERSION so a criteria/instructions edit can't silently serve a stale
    cached answer from before the change."""
    cache_key = f"jev:{SCHEMA_VERSION}:{lead['lead_id']}"
    cached = db.execute(
        "SELECT intent, intent_confidence, buying_stage, priority, request_id, "
        "latency_ms, input_tokens, output_tokens "
        "FROM jev_cache WHERE cache_key = ?", (cache_key,)).fetchone()
    if cached:
        (intent, intent_confidence, buying_stage, priority, request_id,
         latency_ms, input_tokens, output_tokens) = cached
        return dict(intent=intent, method="jev", intent_confidence=intent_confidence,
                  needs_review=intent_confidence < INTENT_CONFIDENCE_FLOOR,
                  buying_stage=buying_stage, priority=priority, request_id=request_id,
                  latency_ms=latency_ms, input_tokens=input_tokens, output_tokens=output_tokens)

    try:
        result = qualify_lead(lead)
    except Exception as e:
        print(f"  [jev call failed for {lead['lead_id']}: {e} — falling back to keyword classifier]")
        return dict(intent=classify_intent_keyword_fallback(lead["message"]), method="keyword_fallback",
                  intent_confidence=None, needs_review=False, buying_stage=None, priority=None,
                  request_id=None, latency_ms=None, input_tokens=None, output_tokens=None)

    db.execute(
        "INSERT OR REPLACE INTO jev_cache "
        "(cache_key, intent, intent_confidence, buying_stage, priority, request_id, "
        "latency_ms, input_tokens, output_tokens) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (cache_key, result.intent, result.intent_confidence, result.buying_stage, result.priority,
         result.request_id, result.latency_ms, result.input_tokens, result.output_tokens),
    )
    db.commit()
    return dict(intent=result.intent, method="jev", intent_confidence=result.intent_confidence,
              needs_review=result.intent_confidence < INTENT_CONFIDENCE_FLOOR,
              buying_stage=result.buying_stage, priority=result.priority, request_id=result.request_id,
              latency_ms=result.latency_ms, input_tokens=result.input_tokens, output_tokens=result.output_tokens)


# ---------------------------------------------------------------------------
def classify_lead(lead: dict, db: sqlite3.Connection) -> dict:
    role = classify_role(lead["title"])
    message = lead["message"]
    base = dict(lead_id=lead["lead_id"], role=role, method="deterministic",
              intent_confidence=None, needs_review=False, buying_stage=None,
              priority=None, request_id=None, latency_ms=None, input_tokens=None,
              output_tokens=None)

    if is_injection(message):
        return {**base, "intent": "injection_attempt"}
    if is_spam(message):
        return {**base, "intent": "spam_or_garbage"}
    if is_job_seeking(message):
        return {**base, "intent": "job_seeking"}

    return {**dict(lead_id=lead["lead_id"], role=role), **classify_intent_jev(lead, db)}


def init_db():
    conn = sqlite3.connect(DB_FILE)
    conn.execute("""CREATE TABLE IF NOT EXISTS jev_cache (
        cache_key TEXT PRIMARY KEY, intent TEXT, intent_confidence REAL,
        buying_stage TEXT, priority TEXT, request_id TEXT,
        latency_ms REAL, input_tokens INTEGER, output_tokens INTEGER,
        fetched_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    # lead_classifications is fully regenerated every run (INSERT OR REPLACE for
    # every lead, every time) — drop and recreate rather than IF NOT EXISTS, so an
    # older schema from before Phase 5 can never linger and silently mismatch.
    conn.execute("DROP TABLE IF EXISTS lead_classifications")
    conn.execute("""CREATE TABLE lead_classifications (
        lead_id TEXT PRIMARY KEY, role TEXT, intent TEXT, method TEXT,
        fetched_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    conn.commit()
    return conn


def main():
    leads = list(csv.DictReader(open(LEADS_FILE, newline="", encoding="utf-8")))
    db = init_db()
    print(backend_status_message() + " — used only for the active_evaluation / "
         "pricing_inquiry / general_research / competitor_recon split; injection, "
         "spam, and job-seeking are detected deterministically and never reach Jev\n")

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
        w.writerows({k: r[k] for k in ("lead_id", "role", "intent", "method")} for r in results)

    detail_fields = ["lead_id", "intent_confidence", "needs_review", "buying_stage", "priority",
                    "request_id", "latency_ms", "input_tokens", "output_tokens"]
    with open(DETAIL_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=detail_fields)
        w.writeheader()
        w.writerows({k: r[k] for k in detail_fields} for r in results)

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

    flagged = [r for r in results if r["needs_review"]]
    if flagged:
        flagged_correct = sum(1 for r in flagged if by_id[r["lead_id"]]["intent"] == labels[r["lead_id"]]["true_intent"])
        errors = [r for r in results if by_id[r["lead_id"]]["intent"] != labels[r["lead_id"]]["true_intent"]]
        errors_caught = sum(1 for r in errors if r["needs_review"])
        print(f"\nFlagged needs_review (intent_confidence < {INTENT_CONFIDENCE_FLOOR}): "
             f"{len(flagged)}/{len(results)} ({flagged_correct}/{len(flagged)} would have been correct anyway)")
        if errors:
            print(f"Of {len(errors)} actual misclassifications, {errors_caught} "
                 f"({errors_caught/len(errors)*100:.0f}%) were flagged needs_review")

    live_calls = [r for r in results if r["latency_ms"] is not None]
    if live_calls:
        avg_latency = sum(r["latency_ms"] for r in live_calls) / len(live_calls)
        total_in = sum(r["input_tokens"] for r in live_calls)
        total_out = sum(r["output_tokens"] for r in live_calls)
        print(f"\nMeasured Jev calls: {len(live_calls)}, avg latency {avg_latency:.0f}ms, "
             f"{total_in} input tokens / {total_out} output tokens total "
             f"(cached calls not re-measured)")


if __name__ == "__main__":
    main()
