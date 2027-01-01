# Jev rebuild notes (Phase 5)

> **Historical, July 2026.** How Jev first replaced the local model. The code has moved on, and three claims below did
> not hold up when they were checked in January 2027. They are kept as written, with the corrections here:
>
> - **94.0% against 93.2% is not an improvement.** Jev won 8 leads and lost 5. A difference that small is what chance
>   looks like (McNemar p = 0.58), and the 400 leads contain only 174 distinct messages.
> - **"96% of errors are caught before they reach a rep" was not true.** The flag was written to a CSV and nothing read
>   it, so every flagged lead was routed like the rest. It does route now.
> - **The cost comparison used Claude Haiku 4.5.** Haiku 5.5 costs a tenth of that. Measured now: $0.035 per 1,000
>   messages for Jev, $0.146 for Haiku 5.5. Jev's advantage is speed.
>
> Current numbers: [evaluation.md](evaluation.md).


Working notes on replacing `classify_intent_llm()`'s free-text prompt-and-parse
step with [TypeSafe AI's Jev](https://typesafe.ai), kept alongside the code
rather than only in a chat history. This documents what was actually built and
where it deviates from the original build guide, not a sales pitch for Jev.

## What changed, and what didn't

**Changed:** the ambiguous 4-way intent split (`active_evaluation` /
`pricing_inquiry` / `general_research` / `competitor_recon`) now runs through
Jev's `Choice` primitive instead of a hand-written prompt parsed as JSON. Two
new signals — `buying_stage` and `priority`, both `Score` primitives — are
computed alongside it in the same parallel call and logged for evaluation.

**Not changed:**
- **Role (persona) classification stays deterministic.** The keyword matcher
  in `classify_role()` already hits 100% accuracy on structured title text —
  moving a solved, audit-critical problem onto a model call would add cost,
  latency, and non-determinism for no accuracy gain. This isn't a case Jev was
  built to improve; see the skill's own guidance: "Keep known rules,
  calculations, exact lookups... in code."
- **Injection / spam / job-seeking detection stays deterministic**, and runs
  *before* Jev is ever called. A security-critical classifier shouldn't
  depend on the judgment of the model an attacker is trying to manipulate —
  true of the Ollama prompt it replaces, equally true of Jev.
- **Routing authority stays 100% in the SQL scoring engine.** `buying_stage`
  and `priority` are logged as a second opinion to evaluate the SQL model
  against, not folded into `scoring_weights.csv` or `scoring_engine.sql`.
  Wiring a new signal into a published, metrics-backed scoring model is a
  separate decision that needs its own accuracy read first — not something to
  do silently in the same change that swaps the intent classifier.

## Deviations from the original build guide

The build guide this phase started from was written generically (a
Tipalti-style AP-automation ICP: `icp_fit`, `segment`, `buying_stage`,
`next_action`, `priority`). This repo already has real, fully-specified ICP
judgment — first pulled from [`config/icp.yaml`](../config/icp.yaml), later
corrected to `jev_qualify.INTENT_DESCRIPTIONS` (see "First live evaluation"
below) — so the generic placeholder criteria were dropped in favor of what
already existed, not invented fresh. Specific deviations:

- **No `icp_fit` Noul.** The SQL scoring engine already computes an
  equivalent holistic fit signal deterministically from firmographics; a
  second, model-driven "does this match the ICP" judgment would duplicate
  that authority rather than add a genuinely new one.
- **No `segment` Choice.** Same reasoning — segment (SMB/mid-market/
  enterprise-equivalent) is derivable from `employee_range` and
  `revenue_band_usd` in `icp.yaml`, which is exactly the kind of exact lookup
  that belongs in code, not a model call.
- **No `next_action` Choice.** Next action here is already a deterministic
  function of the SQL-computed tier (P1 → AE queue, P2 → nurture, P3 →
  archived). Letting Jev independently suggest a next action risks a second,
  competing routing authority — the whole point of Phase 3's design was
  putting routing in auditable SQL a RevOps lead could read without touching
  code.
- **Model pinning:** `TYPESAFE_MODEL` defaults to `jev-latest` for now (early
  evaluation phase); pin an exact version before any real cutover, per the
  guide's own caution that a threshold tuned against one version can drift
  under another.
- **Cost/latency:** rather than quote the guide's published benchmark numbers
  ($0.04/1M input tokens, ~70–500ms/call), `classify_leads.py` measures its
  own latency and token usage per call and prints the aggregate — published
  numbers are a starting point to check against, not a number to repeat as if
  it were this workload's own result. See "Cost, measured against a real
  alternative" below for what the retired Ollama path would have cost run
  through the Anthropic API instead of locally.

## First live evaluation: a regression, and why

The first live run against all 400 leads (real `TYPESAFE_API_KEY`, `jev-latest`)
scored **86.8% (347/400)** — clearly worse than the old Ollama classifier's
93.2%. The confusion matrix pointed at one class: 32 of the 44 disagreements
were `competitor_recon` mistaken for something else.

Cause: `jev_qualify.py`'s `Choice` criteria were built from `config/icp.yaml`'s
`intent.classes`, which has a one-line summary per class —
`competitor_recon: "competitor asking about features/pricing"`. The old
prompt's version of that same class was three times longer and named the
actual distinguishing signal: *"asking unusually detailed technical/
competitive questions (API depth, roadmap, feature comparisons) more
consistent with a competitor doing research than a genuine buyer."* icp.yaml's
one-liner is a human-readable index, not something written to stand alone as a
classifier's only instruction — and handed to Jev on its own, it wasn't enough
to draw the line "asked about pricing" (a real pricing_inquiry) from "asked
about pricing *in unusual technical depth*" (competitor_recon).

Fix: extracted `INTENT_DESCRIPTIONS` into `jev_qualify.py` as one shared
source of truth — the old prompt's already-validated per-class text, now used
by both `build_intent_prompt()` (before it was retired, below) and
`jev_qualify.QUESTIONS["intent"]`, so the two classifiers were judged against
the same definition instead of two independently drifting copies. (It lives
in `jev_qualify.py` rather than `classify_leads.py` because `classify_leads.py`
imports `jev_qualify.SCHEMA_VERSION` — defining the descriptions the other way
round would have made the two modules import each other.) Re-running after
the fix:

| | Old (Ollama) | Jev, v1 (icp.yaml criteria) | Jev, v2 (shared INTENT_DESCRIPTIONS) |
|---|---|---|---|
| Intent accuracy | 373/400 (93.2%) | 347/400 (86.8%) | **376/400 (94.0%)** |
| competitor_recon errors | — | 32 | 16 |

That fix also exposed a second bug: the Jev result cache keyed on `lead_id`
alone, so re-running after editing the criteria would have silently served the
*old, wrong* cached answers — the exact failure mode `intent_llm_cache` in the
original code was already exposed to if its prompt were ever edited, just
never triggered. Fixed by hashing the question schema itself
(`jev_qualify.SCHEMA_VERSION`) into the cache key, so any future
criteria/instructions edit invalidates stale entries automatically.

A third, smaller bug turned up in the shadow-mode comparison script (since
retired along with the rest of the shadow-mode scaffolding, see below): it
checked `needs_review == "1"`, but the CSV column held Python's
`str(True)`/`str(False)`, not `"1"`/`"0"` — so that report section silently
printed nothing on the first two runs, no error, just an absent section.

## Final result

Against the same 400 leads and `labels.csv`:

- **Jev: 94.0% (376/400)** vs. **old classifier: 93.2% (373/400)** — Jev wins
  8 leads the old classifier got wrong, loses 5 the old classifier got right.
- **96% of Jev's own errors (23 of 24) are caught by its own confidence gate**
  (`intent_confidence < 0.6` → `needs_review`), flagging only 9% of leads
  (36/400) for human review to do it. The old classifier had no confidence
  concept at all — every wrong answer it gave looked identical to a right one.
- Measured cost/latency over 320 live calls: ~158ms average, ~598 input /
  ~89 output tokens per call.

**But a better aggregate number isn't the whole story.** Downstream in the SQL
scoring engine, P1 recall dropped from 100% (115/115) to 97.4% (112/115) — 3
leads that used to route correctly to the AE queue now land in P3 nurture.
All three (`L0129`, `L0156`, `L0208`) share the same specific failure: a
strong-fit buyer's `pricing_inquiry` message ("what's the contract size /
annual cost") gets read by Jev as `general_research` instead. This is a
*different* failure mode from anything the old classifier produced — not a
subset of its errors, a new one — which is the honest reason a classifier
swap needs a full downstream re-evaluation (scoring engine included, not just
the classifier's own accuracy number) before anyone treats "94% beats 93.2%"
as a strictly better result. It's still net positive (8 wins vs. 5 losses at
the intent layer, and DQ recall/company-match accuracy are untouched), but
it's a tradeoff, not a strict improvement, and it's worth someone deciding
whether these 3 leads' `pricing_inquiry` phrasing pattern needs a criteria
tweak before this is fully done.

## Rollout: retired

`classify_intent_llm()`, `build_intent_prompt()`, and the Ollama-specific code
path through `llm_backends.py`'s `LLM_BACKEND=ollama` default have been
retired from `classify_leads.py` — Jev is now the only intent classifier that
runs (with a deterministic keyword fallback if the Jev API call itself fails,
same graceful-degradation principle the old code had for an unreachable LLM
backend). `llm_backends.py` itself is **not** removed — `match_company.py`
(company name disambiguation) and `generate_briefs.py` still use it
independently for an unrelated task; Jev only replaced the intent-classifier
use of it.

The shadow-mode scaffolding (`classify_leads_jev.py`, `compare_classifiers.py`,
`data/lead_classifications_jev.csv`) has been removed now that there's nothing
left to shadow — its logic is merged into `classify_leads.py` directly, and
this document plus the git history are the record of the before/after.
`tests/test_jev_qualify.py` remains as the regression suite, including a test
that Jev-call failures still fall back to the keyword classifier rather than
crashing the pipeline.

## Cost, if the retired path had used the Anthropic API instead of Ollama

The retired path was free (local Ollama inference), and `llm_backends.py` had
an `anthropic` backend option sitting unused (`LLM_BACKEND` defaulted to
`ollama`). The guide this phase started from quoted Jev at $0.04/1M input
tokens with output free — useful, but it skips the comparison that actually
matters for anyone weighing this against a hosted-API LLM: what would the
*same* prompt have cost run through Claude instead of Ollama, at this
workload's own volume?

**Method:** reconstructed `build_intent_prompt()`'s exact output for the 320
real leads that reached the LLM step in this run (not a hypothetical — the
actual title/message text from `data/leads.csv`), summed to 255,682 characters
/ ~63,920 input tokens (chars÷4 heuristic — not a live `count_tokens` call,
since that needs an `ANTHROPIC_API_KEY` this environment doesn't have
configured for this project; flagged as an estimate throughout). Output was
never measured, since Ollama was actually used — estimated at ~45 tokens/call
(a one-field JSON blob: intent + confidence + one-sentence reason), well under
Jev's 89 tokens/call for a 3-answer response, giving ~14,400 output tokens
total.

| | Model | Rate ($/1M in / out) | Cost, 320 calls | At ~400 leads/wk |
|---|---|---|---|---|
| Hardcoded in `llm_backends.py`'s unused `anthropic` backend | `claude-sonnet-4-6` | $3.00 / $15.00 | **$0.41** | ~$1.77/mo, ~$21/yr |
| Current-generation equivalent | `claude-sonnet-5` | $2.00 / $10.00 | **$0.27** | ~$1.18/mo, ~$14/yr |
| Cost-appropriate for a 4-way classification task | `claude-haiku-4-5` | $1.00 / $5.00 | **$0.14** | ~$0.59/mo, ~$7/yr |
| What actually ran (measured tokens, vendor's quoted input rate) | Jev | $0.04 / — | **$0.008** | ~$0.03/mo, ~$0.40/yr |
| What actually ran before Phase 5 | Ollama, local | $0 | $0 | $0 |

Two things worth saying plainly: **`llm_backends.py`'s `call_anthropic()`
hardcodes `claude-sonnet-4-6`**, a previous-generation model that's now
priced *higher* than the current `claude-sonnet-5` for the same task — a
model string that's gone stale sitting in an unused code path, not something
this phase changed or is fixing (see `llm_backends.py` if it's ever
un-shelved). And **at this project's actual volume, none of this is a real
cost decision** — the gap between "free local model" and "$21/year on a
frontier hosted model" rounds to noise against an SDR's salary. Jev was
adopted for the typed-output/confidence-gating properties documented above,
not because $21/year was a problem worth solving.
