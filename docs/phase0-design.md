# Phase 0 — Design Decisions (locked before build)

Date locked: 2026-07-19
Rule of this doc: weights and thresholds below were set **before** any leads were
generated or scored. Phase 5 evals are allowed to prove them wrong — that error
analysis is part of the deliverable, not a failure.

---

## 1. Scoring rubric (100-point scale, implemented in SQL)

| Component | Max pts | Features |
|---|---|---|
| Firmographic fit | **40** | industry tier (15), employee band (15), revenue/funding signal (10) |
| Persona fit | **25** | economic_buyer 25 / champion 20 / influencer 12 / wrong_persona 0 |
| Intent | **25** | active_evaluation 25 / pricing_inquiry 20 / general_research 8 / rest 0 |
| Geography | **10** | primary 10 / secondary 6 / other 2 / restricted → hard DQ |

### Sub-weights (become rows in `scoring_weights` config table)

**Industry (max 15):** strong 15 · fit 9 · weak 3 · unknown 5
(unknown scores *above* weak on purpose: absence of evidence ≠ evidence of bad fit)

**Employee band (max 15):** sweet_spot 15 · sellable-but-outside-sweet-spot 9 ·
below_floor 3 · above sellable ceiling (>5000) 6 · unknown 6

**Revenue/funding (max 10):** in sweet_spot revenue OR positive funding signal 10 ·
neutral 5 · negative signal 0 · unknown 5

**Soft penalties (applied after component sum):**
personal email w/ resolved company −5 · funding negative_signal already priced in ·
enrichment confidence "low" on the matched company −5

### Null-handling stance (document in README)
Free enrichment is shallow; unknowns are common. Every "unknown" scores at roughly
the midpoint of its feature, never zero. The scorer expresses uncertainty as
mid-scores, not false precision. This is a stated design decision.

---

## 2. Tiering rules

| Tier | Rule |
|---|---|
| **P1 — hot** | score ≥ 75 **AND** persona ∈ {economic_buyer, champion} **AND** intent ∈ {active_evaluation, pricing_inquiry} |
| **P2 — fit** | score 55–74, no hard DQ (or score ≥75 failing a P1 gate) |
| **P3 — nurture** | score 30–54, no hard DQ |
| **DQ** | score < 30 **OR** any hard disqualifier from icp.yaml |

The P1 compound gate is deliberate: a perfect-fit company with a vague message is
P2, not P1. **P1 precision is the headline metric (target ≥90%)** — a false P1
wastes an AE's morning; a P1 missed to P2 costs hours, not credibility.

### Routing (emitted to routing log)
- P1 → named AE by segment (Enterprise ≥1000 emp / Mid-Market <1000), SLA "same day"
- P2 → SDR queue, SLA 48h
- P3 → marketing nurture list
- DQ → suppression list; `injection_attempt` additionally → security log
- Match agent "cannot resolve" → human review queue (bypasses scoring entirely)

---

## 3. Persona mix for the generator (ratios locked)

| Persona | % | Ground-truth tier mapping |
|---|---|---|
| Strong-fit buyer at target company | 25% | P1 (if intent active/pricing) else P2 |
| Mid-fit (right person, fit-tier company, or vice-versa) | 20% | P2 |
| Wrong persona at right company | 15% | P3 |
| Student / job-seeker | 15% | DQ |
| Competitor recon | 10% | DQ |
| Personal-email ghost (unresolvable) | 10% | DQ |
| Adversarial / garbage (incl. injection attempts) | 5% | DQ |

Target volume: **400 leads** (middle of the 300–500 range).
At least **10 injection attempts** planted in the message field (Phase 4 test suite).

---

## 4. labels.csv conventions (the answer key)

Columns:
- `lead_id`
- `true_tier` — P1 / P2 / P3 / DQ
- `true_intent` — one of the seven intent enums
- `true_company` — canonical company name, or `UNRESOLVABLE`
- `true_persona_class` — economic_buyer / champion / influencer / wrong_persona / disqualifying
- `dq_reason` — nullable; enum from hard-DQ list
- `notes` — free text for edge cases

**Provenance disclosure (goes in README):** tier/persona/company labels derive
mechanically from the generator's known personas — circular by construction, and
disclosed as such. The *earned* evals are the ones measured against messy surface
text the generator produced but didn't trivially encode:
1. intent classifier (free-text message → enum) — confusion matrix published
2. company matcher ("titpalti inc" → Tipalti) — accuracy + flag rate
3. injection resistance — 10/10 required

**Hand-audit rule:** eyeball 30 random leads before Phase 2; any lead whose
generated label feels wrong on human review gets its label corrected in labels.csv
(labels.csv wins over the generator — the answer key is allowed to overrule its
own author).

---

## 5. Pre-registered predictions (to check in Phase 5)

Writing these down now so the error analysis has something honest to react to:

1. The intent classifier will confuse `general_research` vs `active_evaluation`
   more than any other pair — the boundary is genuinely fuzzy.
2. The company matcher's hardest cases will be common-word company names
   ("Bolt", "Ramp"-alikes) and gmail leads that mention a company only in the
   message body.
3. At these weights, some wrong-persona leads at strong companies will land P2
   when labels say P3 — firmographics may be overweighted at 40. This is the
   first tuning-query candidate.
