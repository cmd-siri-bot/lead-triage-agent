"""
jev_qualify.py — the typed intent/buying_stage/priority questions classify_leads.py
runs through TypeSafe AI's Jev. Owns REMAINING_INTENTS/INTENT_DESCRIPTIONS
(classify_leads.py imports them from here, not the reverse — see the note at
the top of classify_leads.py's Step 3 for why the dependency runs this way).

Runs after the same deterministic pre-filters classify_leads.py already applies
(is_injection / is_spam / is_job_seeking) — those stay deterministic on purpose.
A security-critical classifier shouldn't depend on the judgment of the model an
attacker is trying to manipulate, and that was equally true of the free-text
Ollama prompt this replaced. Role (persona) classification also stays as-is:
the existing keyword matcher already hits 100% accuracy on structured title
text, which is exactly the case where a deterministic lookup beats a model
call — moving it to Jev would add cost and non-determinism to an
already-solved, audit-critical signal for no accuracy gain.

Three typed questions run in one parallel call over (title, message):
  - intent: the 4-way ambiguous split (active_evaluation / pricing_inquiry /
    general_research / competitor_recon), a Choice with real confidence
    instead of a "confidence" field the retired Ollama prompt just asked the
    model to make up inside a JSON blob.
  - buying_stage: a signal the old pipeline never computed — how far along
    the message reads in an active buying motion. Logged for evaluation, not
    yet wired into scoring_engine.sql; folding it into the published SQL
    scoring model is a separate decision once there's an accuracy read on it,
    not something to do silently in the same change that swapped the intent
    classifier.
  - priority: a signal — a holistic priority read on the message text alone.
    Logged and compared against the SQL-derived final tier for calibration.
    It does NOT drive routing: routing authority stays 100% in the SQL
    scoring engine (config/scoring_weights.csv, sql/scoring_engine.sql) —
    this is a second opinion to check that model against, not a replacement
    for it.

INTENT_DESCRIPTIONS below are the same definitions the old Ollama prompt used,
not config/icp.yaml's thinner one-line summary. An earlier version of this
module built criteria from icp.yaml directly; that version scored 86.8%
against the old classifier's 93.2%, with errors concentrated almost entirely
in competitor_recon, because icp.yaml's one-liner ("competitor asking about
features/pricing") drops the actual distinguishing cue — API depth, roadmap,
feature-comparison questions, "more consistent with a competitor doing
research than a genuine buyer" — that INTENT_DESCRIPTIONS has and icp.yaml
never did. See docs/jev-rebuild-notes.md.
"""

import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path

from typesafe_sdk import Choice, Score

from jev_client import get_client

ROOT = Path(__file__).resolve().parent.parent

# Source of truth for the 4-way ambiguous intent split — classify_leads.py
# imports these from here (not the other way around) so the two modules don't
# import each other. Injection/spam/job_seeking are handled deterministically
# in classify_leads.py and never appear here; they're not ambiguous, so Jev
# never needs to be asked about them.
REMAINING_INTENTS = ["active_evaluation", "pricing_inquiry", "general_research", "competitor_recon"]

# What distinguishes these four classes. config/icp.yaml's one-line versions
# are a human-readable summary, not this: they're too thin to hand a classifier
# standalone. (This is what caused Jev to regress hard on competitor_recon on
# first pass, before this dict existed — see docs/jev-rebuild-notes.md.)
INTENT_DESCRIPTIONS = {
    "active_evaluation": "actively comparing vendors, has budget/timeline, wants a demo",
    "pricing_inquiry": "asking about cost/pricing directly, no other strong signal",
    "general_research": "early-stage, vague, just learning about the space",
    "competitor_recon": (
        "asking unusually detailed technical/competitive questions (API depth, "
        "roadmap, feature comparisons) more consistent with a competitor doing "
        "research than a genuine buyer"
    ),
}

QUESTIONS = {
    "intent": Choice(
        instructions=(
            "Classify the intent of this inbound sales lead's message into "
            "exactly one of these categories."
        ),
        criteria={k: INTENT_DESCRIPTIONS[k] for k in REMAINING_INTENTS},
    ),
    "buying_stage": Score(
        instructions="How far along is this message in an active buying motion?",
        criteria=[
            "No signal — no mention of timeline, budget, or comparison shopping.",
            "Early research — learning about the space, no concrete plan yet.",
            "Actively evaluating — names a timeline, budget, or is comparing vendors.",
        ],
    ),
    "priority": Score(
        instructions=(
            "Read only this lead's title and message (no firmographic or "
            "company data) — how urgently does this message alone suggest a "
            "rep should follow up?"
        ),
        criteria=["Low", "Medium", "High"],
    ),
}

# Fingerprint of the question schema — included in classify_leads_jev.py's cache
# key so a criteria/instructions edit (like the one documented above) can never
# silently serve stale cached answers from before the change. The old
# classify_intent_llm() cache had no equivalent and would have had this exact
# bug if its prompt were ever edited after leads were already cached.
_schema_repr = json.dumps(
    {k: q.model_dump() for k, q in QUESTIONS.items()}, sort_keys=True)
SCHEMA_VERSION = hashlib.sha256(_schema_repr.encode()).hexdigest()[:12]


@dataclass
class JevQualification:
    intent: str
    intent_confidence: float
    buying_stage: str
    buying_stage_confidence: float
    priority: str
    priority_confidence: float
    model: str
    request_id: str
    latency_ms: float
    input_tokens: int
    output_tokens: int


def qualify_lead(lead: dict) -> JevQualification:
    """One parallel call over (title, message) — no prompt template, no JSON
    parsing, no retry-on-malformed-response; answers are constrained to the
    options declared in QUESTIONS.

    Measures its own latency and token usage rather than quoting published
    benchmark numbers — those are a starting point, not a guarantee for this
    workload, and compare_classifiers.py reports the measured figures instead."""
    state = {"title": lead["title"], "message": lead["message"]}
    start = time.perf_counter()
    response = get_client().system_one(state=state, questions=QUESTIONS)
    latency_ms = (time.perf_counter() - start) * 1000
    return JevQualification(
        intent=response.choices["intent"].choice,
        intent_confidence=response.choices["intent"].confidence,
        buying_stage=response.scores["buying_stage"].score,
        buying_stage_confidence=response.scores["buying_stage"].confidence,
        priority=response.scores["priority"].score,
        priority_confidence=response.scores["priority"].confidence,
        model=response.model,
        request_id=response.request_id,
        latency_ms=latency_ms,
        input_tokens=response.usage.input_tokens,
        output_tokens=response.usage.output_tokens,
    )
