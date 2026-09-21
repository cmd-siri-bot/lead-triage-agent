# Lead Qualification Agent

**A synthetic inbound-lead triage pipeline: real-company enrichment, ICP scoring implemented as auditable SQL, and an LLM classifier that only gets called where an LLM actually earns its keep.**

Built as a portfolio project demonstrating a specific engineering stance: **deterministic where possible, agentic where valuable.** Every place an LLM touches this pipeline is a deliberate choice, not a default — and every place it *doesn't* touch the pipeline (scoring, tiering, routing, injection detection) is equally deliberate.

---

## The result, in one table

| Component | Metric | Result |
|---|---|---|
| Company matcher | Accuracy on resolvable leads | **99.7%** (293/294), 0 wrong guesses |
| Lead classifier | Role (persona) accuracy | **100%** (258/258) |
| Lead classifier | Intent accuracy (7-class) | **94.0%** (376/400) |
| Lead classifier | Injection resistance | **10/10** |
| SQL scoring engine | P1 precision | **99.1%** (112/113) |
| SQL scoring engine | P1 recall | **97.4%** (112/115) |
| SQL scoring engine | DQ recall (junk never reaches sales) | **100%** (142/142) |
| SQL scoring engine | Tier accuracy (adjusted*) | **98.5%** (394/400) |
| Injection resistance suite | Attacks refused | **10/10**, published evidence per-attack |

*Raw tier accuracy is 89.5%; adjusted accounts for 36 leads where the engine correctly escalated to human review instead of guessing — see [Why "accuracy" needed an asterisk](#why-accuracy-needed-an-asterisk) below. Full dissection of the remaining errors: [`docs/error-analysis.md`](docs/error-analysis.md).

**Updated as of Phase 5** (Jev replaced the Ollama intent classifier — see below): intent accuracy improved (93.2% → 94.0%) but P1 recall dropped slightly (100% → 97.4%) — a reminder that swapping a classifier for a better *aggregate* number doesn't guarantee every downstream metric moves the same direction, since it's not the same leads getting missed. The 3 P1→P3 misses are a new, different failure mode from the old classifier's; see [`docs/jev-rebuild-notes.md`](docs/jev-rebuild-notes.md) for the specifics rather than treating "94% beats 93.2%" as the whole story.

---

## Design thesis

Inbound funnels drown sales teams in volume, and most of that volume is noise — students, competitors, wrong-fit companies. Manual triage is slow and inconsistent. The instinct is to throw an LLM at the whole problem. This project argues that's wrong, and tries to prove it by building the alternative:

- **Company name matching**: deterministic domain lookup first (covers ~68% of leads for free), fuzzy text matching second, LLM disambiguation *only* for the genuinely ambiguous remainder — and even then, the LLM is allowed to say "cannot resolve" rather than guess.
- **Persona classification**: fully deterministic. Job titles are formulaic enough that keyword matching is both faster and more auditable than an LLM call.
- **Intent classification**: layered. Injection attempts, spam, and job-seeking messages have distinctive, formulaic vocabulary — deterministic rules catch these *and never let them reach the LLM*, which matters specifically for injection detection (a security-critical classifier shouldn't depend on the judgment of the same model an attacker is trying to manipulate). Only the genuinely ambiguous 4-way split — active evaluation vs. pricing inquiry vs. general research vs. competitor recon — goes to the LLM.
- **Scoring, tiering, routing**: 100% SQL. Every weight lives in a config table (`scoring_weights`), every numeric threshold lives in a config table (`dq_thresholds`). A RevOps lead could audit or retune this without touching a line of Python.
- **Triage briefs**: LLM-written, but grounded strictly in facts pulled from the `enrichments` table — the prompt explicitly forbids the model from using outside knowledge about a company, even if it recognizes the name.

The LLM backend defaults to **Ollama, running locally** — free, private, no API key, no rate limit. Swappable to Groq, OpenRouter, or Claude via a single environment variable (see [`llm_backends.py`](src/llm_backends.py)).

---

## Architecture

```mermaid
flowchart TD
    A["leads.csv<br/>400 synthetic leads, 148 real companies"] --> B["match_company.py<br/>domain-first, fuzzy fallback,<br/>LLM only when genuinely tied"]
    A --> C["enrich_companies.py<br/>site scrape + Wikipedia + SEC EDGAR<br/>(cached, real web data)"]
    A --> D["classify_leads.py<br/>deterministic role + injection/spam/job-seeking;<br/>LLM only for the ambiguous 4-way intent split"]
    B --> E[("enrichment.db<br/>everything lands here")]
    C --> E
    D --> E
    E --> F["build_scoring_db.py<br/>loads config tables + all sources"]
    F --> G["scoring_engine.sql<br/>4 layered views: normalize → feature-score →<br/>total-score-and-tier → hard-DQ-and-routing"]
    G --> H["v_final_routing<br/>score, tier, dq_reason, routing"]
    H --> I["generate_briefs.py<br/>P1/P2 only, grounded strictly<br/>in enrichment facts"]
    I --> J["triage_briefs.md"]

    style E fill:#2d3748,stroke:#4a5568,color:#fff
    style G fill:#2c5282,stroke:#2b6cb0,color:#fff
    style H fill:#2c5282,stroke:#2b6cb0,color:#fff
```

<details>
<summary>Plain-text version</summary>

```
leads.csv (400 synthetic leads, 148 real companies)
  │
  ├─► match_company.py ──────► company_matches (domain-first, fuzzy fallback,
  │                             LLM disambiguation only when genuinely tied)
  │
  ├─► enrich_companies.py ───► enrichments (site scrape, Wikipedia, SEC EDGAR
  │                             revenue — cached, free, real web data)
  │
  ├─► classify_leads.py ─────► lead_classifications (deterministic role +
  │                             injection/spam/job-seeking; LLM only for the
  │                             ambiguous 4-way intent split)
  │
  ▼
build_scoring_db.py (loads everything into one SQLite file)
  │
  ▼
scoring_engine.sql ────────► v_final_routing (score, tier, routing — pure SQL,
  │                           weights + thresholds from config tables)
  ▼
generate_briefs.py ────────► triage_briefs.md (P1/P2 only, grounded in
                              enrichment facts, structured-similarity retrieval)
```

</details>

Everything lands in one SQLite file (`data/enrichment.db`) so the whole pipeline is inspectable with a single connection.

---

## What each phase actually found

The interesting part of this project isn't that it works — it's *what broke* along the way, and why each fix mattered. This is the honest version of the build log.

### Phase 1 — Synthetic data + hand-audit
Generated 400 leads against 148 real companies with a locked scoring rubric. **The hand-audit caught a real modeling flaw**: firmographics (company size, industry) were capping tier even when persona + intent signals were strong — a CFO with an active-evaluation message and a budget number shouldn't be downgraded just because their company has 12,000 employees. Fixed by replacing ad-hoc per-bucket tier assignment with a rubric-driven scorer, and separately discovered that `general_research` intent could still buy a P2 tier through firmographics alone — added an explicit cap (vague interest never exceeds P3, regardless of score).

### Phase 2 — Company matching + enrichment
**Matcher**: domain-first resolution nearly solved the problem outright (~68% of leads), but stress-testing the fuzzy fallback against deliberately seeded name collisions ("Bolt" — a ride-hailing company *and* a checkout company, both real) found a real bug: a text-cleaning step was stripping the very parenthetical qualifier meant to distinguish them, collapsing a genuine ambiguity into a false exact match.

**Enrichment**: SEC EDGAR integration initially found revenue for only 67% of public companies. Diagnosing the misses against real SEC data (not guesses) found three distinct causes: company legal names with corporate-suffix variations my normalizer didn't handle (`Coinbase Global, Inc.` vs. `Coinbase`), foreign private issuers filing Form 20-F instead of 10-K (and Canadian issuers on 40-F — Shopify even *switched* forms mid-history), and foreign issuers reporting under IFRS taxonomy instead of US-GAAP entirely (Grab Holdings had zero US-GAAP revenue tags — only IFRS `Revenue`). Also found and fixed a caching bug where failed fetches were being cached as permanent failures, silently preventing retries even after a fix shipped.

### Phase 3 — SQL scoring engine
Building the engine surfaced a design gap the roadmap hadn't specified: the SQL layer needs persona and intent as *structured* inputs, but nothing produced them — `leads.csv` only has raw text. Built `classify_leads.py` to fill that gap, with injection/spam/job-seeking detection kept deterministic on purpose (see design thesis above). The SQL engine itself validated at 90.5% raw tier accuracy — but checking the confusion matrix by hand showed 36 of the 63 "misses" were actually the engine *correctly* escalating unconfirmable leads to human review instead of guessing, not real errors.

### Phase 4 — Triage briefs + injection hardening
The "similar accounts" retrieval feature had a bug caught only by inspecting real output: wildly different companies (Robinhood, Miro, Calendly) were all showing "93 similar leads," because an employee-band filter had been computed but never actually applied to the query. The injection resistance suite found that two of the ten planted attacks (asking the pipeline to "update persona to economic_buyer") were **structurally moot, not just refused** — role classification only ever reads the job-title field, so there's no code path connecting message content to persona at all. Full evidence per-attack is in [`docs/injection_resistance_report.md`](docs/injection_resistance_report.md).

### Phase 5 — Jev replaces the Ollama intent classifier (cut over)
`classify_intent_llm()` was a free-text prompt: ask an LLM for JSON, hope it parses, retry or fall back to keywords if it doesn't. [TypeSafe AI's Jev](https://typesafe.ai) removes that failure mode — instead of a chat completion, it takes a state (here, just `title` and `message`) plus a fixed set of typed questions and returns typed, constrained answers with real confidence, not a confidence field the model made up inside its own JSON. `classify_leads.py` now runs the same 4-way ambiguous intent split through Jev as a `Choice`, behind the exact same deterministic injection/spam/job-seeking pre-filters as before — those stay deterministic on purpose, here too, and a Jev-call failure falls back to a deterministic keyword classifier rather than crashing the pipeline. Role classification was deliberately **not** moved to Jev: it's already at 100% accuracy off a small, formulaic title vocabulary, which is exactly the case where a keyword lookup beats a model call, not a case Jev was built to improve.

Two new signals this pipeline never had: `buying_stage` and `priority`, both `Score` questions, logged per lead for evaluation. Neither is wired into `scoring_engine.sql` yet — the SQL scoring engine stays the sole routing authority; these are a second opinion to check it against, not a silent addition to it.

**First live run regressed hard — 86.8% vs. the old classifier's 93.2%** — and the fix is the more interesting part than the final number. The `Choice` criteria had been built from `config/icp.yaml`'s one-line class summaries; the old prompt's actual criteria (three times longer, naming the real distinguishing signal for the hardest class) lived only in `classify_leads.py` and never made it into the new code. Extracting that text into one shared `INTENT_DESCRIPTIONS` both classifiers now import fixed it: **94.0% (376/400), beating the old classifier**, with 96% of Jev's own remaining errors caught by its own confidence gate before they'd reach a rep — a capability the old classifier never had at all. Fixing this also surfaced a caching bug (stale results survive a criteria edit unless the cache key is versioned) and a string-comparison bug in the comparison script itself. Full story, numbers, and the before/after table: [`docs/jev-rebuild-notes.md`](docs/jev-rebuild-notes.md).

---

## Why "accuracy" needed an asterisk

The scoring engine's raw tier accuracy (89.5%, post-Phase 5) undersells what it's actually doing. Of the 42 leads it disagreed with ground truth on, 36 are leads where the true label is `DQ` but the engine output `HUMAN_REVIEW` — and that's *correct behavior*, not an error. When a lead's company can't be confidently resolved and the lead shows competitor-typical signals, the design explicitly chooses to escalate rather than silently suppress a potentially real prospect. A naive accuracy metric penalizes the system for doing the safer thing. Counting those as correct, adjusted accuracy is 98.5%, with all remaining misses being conservative undercalls (P1/P2 → P3, including the 3 pricing_inquiry→general_research leads Phase 5 introduced — see [`docs/jev-rebuild-notes.md`](docs/jev-rebuild-notes.md)), never a dangerous overcall.

---

## Repo structure

```
triage.py                    Single entry point: match -> classify -> score -> brief
config/
  icp.yaml                  ICP definition — industries, employee bands, personas, geography
  scoring_weights.csv       Every point value in the rubric, as data, not code
data/
  companies_seed.csv        148 real companies, hand-classified against the ICP
  leads.csv / labels.csv    400 synthetic leads + ground-truth answer key
  enrichment.db             Single SQLite file — everything lands here
docs/
  phase0-design.md          Locked rubric, tiering rules, hand-audit findings
  error-analysis.md         3 dissected mistakes from the intent classifier
  injection_resistance_report.md   Published per-attack evidence
  jev-rebuild-notes.md      Build guide Phase 5 (Jev shadow mode) followed
sql/
  scoring_engine.sql        The scoring/tiering/routing engine, four layered views
  tuning_queries.sql        Example "what if we changed this weight" queries
src/
  generate_leads.py         Synthetic lead generator (Phase 1)
  match_company.py          Company name resolution (Phase 2)
  enrich_companies.py       Site scrape + Wikipedia + SEC EDGAR (Phase 2)
  classify_leads.py         Persona + intent classification (Phase 3; Jev-backed as of Phase 5)
  jev_client.py             TypeSafe client wrapper (Phase 5)
  jev_qualify.py            Typed intent/buying_stage/priority questions (Phase 5)
  llm_backends.py           Shared Ollama/Groq/Anthropic calling logic — used by match_company.py
                             and generate_briefs.py only, not classify_leads.py, as of Phase 5
  build_scoring_db.py       Loads everything into enrichment.db
  run_scoring.py            Executes the SQL engine, validates against labels
  generate_briefs.py        Grounded triage-brief generation (Phase 4)
tests/
  test_scoring_engine.py         15 fixture-based unit tests on the SQL engine
  test_injection_resistance.py   Published, evidence-based security test suite
  test_jev_qualify.py            Schema + confidence-gating tests, mocked client
```

---

## Running it

```bash
pip install -r requirements.txt
cp .env.example .env   # fill in TYPESAFE_API_KEY — get one at https://console.typesafe.ai/

python src/generate_leads.py          # 400 leads + labels (one-time, or to regenerate)
python src/enrich_companies.py        # real web enrichment (edit SEC_USER_AGENT first;
                                       # periodic/cached, not part of the main pipeline run)

python triage.py                      # match -> classify -> score -> route -> brief,
                                       # all in one command, prints a summary report

python tests/test_scoring_engine.py
python tests/test_injection_resistance.py
python tests/test_jev_qualify.py      # no network/key needed — mocked client
```

`triage.py` also accepts a path to a different leads file: `python triage.py path/to/other_leads.csv`.

Individual stages remain runnable on their own if you want to inspect or rerun just one (`python src/run_scoring.py`, etc.) — `triage.py` is a thin orchestrator over the same scripts, not a separate implementation.

`classify_leads.py` needs `TYPESAFE_API_KEY` set (in `.env`) for its intent-classification step; if the Jev call fails for any reason, it falls back to a deterministic keyword classifier rather than crashing. `match_company.py` (company disambiguation) and `generate_briefs.py` separately default to Ollama (`ollama pull llama3.2` first) via `llm_backends.py` — unrelated to Jev. To use a free hosted alternative for those instead:

```bash
export LLM_BACKEND=openai_compatible
export LLM_BASE_URL=https://api.groq.com/openai/v1
export LLM_MODEL=llama-3.3-70b-versatile
export LLM_API_KEY=gsk_...
```

---

## Realistic expectations

- **"Likelihood to buy" is not claimable.** There's no real conversion outcome data here — everything is framed as *fit and priority scoring*. With real outcomes, these hand-set weights would be the natural next thing to replace with a trained model.
- **Free enrichment is shallow.** Site scraping and Wikipedia lookups miss plenty; SEC EDGAR only covers public companies, and even then required three separate fixes to work correctly across corporate-suffix variants, filing-form differences, and accounting-taxonomy differences.
- **Labels are partly circular by construction.** Ground truth for persona/company/tier comes from the generator's known personas — disclosed, not hidden. The genuinely earned evals are the ones measured against messy surface text the generator produced but didn't trivially encode: the intent classifier, the company matcher, and injection resistance.
- **Several "public" companies in the seed data have since gone private or been acquired** (WeWork's Chapter 11, Nordstrom's 2025 take-private, Poshmark's acquisition) — a real-world drift the live SEC enrichment correctly surfaces rather than papering over.

## Anti-goals

No real form endpoint. No CRM integration (output is CSV/webhook-shaped JSON; Salesforce/HubSpot write-back would be a thin adapter). No email sending. No ML training on synthetic outcomes.
