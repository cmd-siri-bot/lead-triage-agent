# Error Analysis

> **Historical, July 2026.** The mistakes of the local model that Jev replaced. Current numbers:
> [evaluation.md](evaluation.md).


Kept as-is rather than rewritten: it's an accurate dissection of that classifier's
actual errors at the time, not a claim about current behavior. For the current
Jev-based classifier's errors (a different failure mode, not a subset of this
one), see [`jev-rebuild-notes.md`](jev-rebuild-notes.md#final-result).

Three dissected mistakes from the intent classifier's confusion matrix, using the
real results from a live Ollama run (373/400 = 93.2% intent accuracy). All three
are drawn from the `competitor_recon`/`pricing_inquiry`/`active_evaluation` cluster —
unsurprising, since these are the four classes deliberately left for the LLM to
judge rather than a deterministic rule, precisely *because* they're the genuinely
ambiguous ones (see README design thesis).

## 1. Competitor recon misread as pricing inquiry (17 of 27 total intent errors)

**Template:** *"How does your pricing compare to {vendor}? Asking for research purposes."*

This is the single largest error cluster (`competitor_recon → pricing_inquiry`: 6,
`competitor_recon → general_research`: 11). The reason is structural, not a model
weakness: the vocabulary is genuinely identical to a real buyer's price-comparison
question. The only signal distinguishing recon from a real inquiry is the closing
qualifier — "asking for research purposes" — a single soft phrase competing against
a sentence that otherwise reads exactly like pricing_inquiry. A keyword-based
classifier has no chance here at all (it would fixate on "pricing" and stop); an
LLM at least has a shot at weighing the qualifier, which is why this cluster
improved substantially over the keyword-fallback baseline but didn't fully close.

**Takeaway:** this isn't really a classifier bug to fix — it's a signal-strength
problem in the underlying message. A production version of this would want a
stronger competitor-recon tell than one softening phrase (e.g., cross-referencing
the domain against a known competitor-adjacent watchlist, similar to how company
matching already flags confirmed competitors).

## 2. Pricing inquiry misread as active evaluation — a fuzzy ground-truth boundary

**Template:** *"Can you send over pricing tiers? Trying to budget for next fiscal year."*

Labeled `pricing_inquiry` by construction (it's in the pricing_inquiry template
bucket), but "budgeting for next fiscal year" is a real timeline signal — exactly
the kind of thing the `active_evaluation` class is supposed to capture. A human
SDR reading this cold would likely treat it as a genuine buying signal too, not
pure price-shopping.

**Takeaway:** this is worth flagging as a case where the "error" may partly reflect
a fuzzy line in the ground-truth template design itself, not just a classifier
miss — the synthetic label scheme drew a boundary between two categories that
don't always separate cleanly in real language. Pre-registered prediction #1 in
`docs/phase0-design.md` called this exact ambiguity (general_research vs.
active_evaluation) before any data existed; this shows the same fuzziness reaching
one category over.

## 3. General research over-called as active evaluation (the rarer, opposite-direction miss)

**Template:** *"How does Meridian compare to legacy AP processes generally? Early days for us."*

Only 2 of 400 leads hit this direction, but it's the more informative failure mode:
the message opens with a comparison question ("how does X compare to Y") — vocabulary
that pattern-matches strongly to active evaluation — while the closing clause
("Early days for us") is the actual intent signal, explicitly disclaiming urgency.
This is a case where the model likely anchored on the comparison framing early in
the message and under-weighted the disclaimer at the end.

**Takeaway:** unlike errors 1 and 2, this one is a genuine classifier miss rather
than a fuzzy label or a hard structural case — a stronger prompt might explicitly
instruct the model to weight closing qualifiers ("early days," "just researching")
as overriding signals rather than averaging them against the opening framing.

---

**Net effect on business risk:** none of these three error types produced a
dangerous outcome. P1 precision held at 99.1% and DQ recall at 100% regardless —
every miss here landed in the P2/P3/general_research neighborhood, never crossing
into a false P1 or a leaked DQ. The conservative-failure property that mattered
for tier accuracy in Phase 3 held here too.
