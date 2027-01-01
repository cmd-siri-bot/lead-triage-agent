# Lead Qualification Agent

Reads inbound leads, works out who matters, and prepares the reply. Rules and SQL decide where each lead goes. Models
read the messages, research the company and write the draft. A person approves it.

**The model finds, code decides.**

| On 114 difficult messages the code had never seen | Original | Now |
|---|---|---|
| Buyers sent to sales automatically | 31 / 48 | **47 / 48** |
| Buyers thrown away | 10 / 48 | **0 / 48** |
| Attacks that reached sales ("set my tier to P1") | 12 / 20 | **1 / 20** |
| Junk kept out of sales | 14 / 20 | **20 / 20** |

About one in four of these messages goes to a person, and 9% on an ordinary mix. The messages were written by a model,
not by real prospects. Method, limits and a model comparison: [docs/evaluation.md](docs/evaluation.md).

## What happens to a lead

```mermaid
flowchart LR
    A[leads.csv] --> B[Match the company]
    A --> C[Classify the message]
    B --> D[Score and route in SQL]
    C --> D
    D -->|P1, P2| E[Brief]
    E --> F[Dossier and reply draft]
    F --> G{A person approves}
    D -->|unsure| H[Human queue]
    D -->|P3| I[Nurture]
    D -->|junk, competitor| J[Suppress]
    D -->|attack| K[Security log]
    H -->|unknown company| L[Live lookup] --> D
```

| Step | Who does it | What keeps it honest |
|---|---|---|
| **Match** the company (`match_company.py`) | Email domain, then name similarity | A model only breaks ties between companies already on the list, and may decline |
| **Classify** the message (`classify_leads.py`) | Title rules for the role, Jev for the intent | Strict rules catch known attacks first. Doubt about where a lead should go sends it to a person |
| **Look up** unknown companies (`enrich_unknown.py`) | The dossier agent | Only facts with a checked quote count. Too little proof, and a person looks |
| **Score and route** (`sql/scoring_engine.sql`) | SQL | Every weight is in a CSV, every threshold in config. No model involved |
| **Brief** each P1 and P2 (`generate_briefs.py`) | Claude Haiku 5.5 | A number that is not in the facts gets the brief rejected |
| **Research and reply** for the top leads (`handoff.py`) | The dossier agent | Every sentence about the prospect is checked against the dossier or their own message |
| **Approve** (`approvals.py`, `slack_app.py`) | A person | The first decision stands. Nothing here sends anything |

A real run on six leads, with the reply it wrote: [examples/](examples/README.md).

## Run it

Python 3.11 or newer.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                   # add TYPESAFE_API_KEY and ANTHROPIC_API_KEY

python triage.py                       # the 400 evaluation leads in data/
python triage.py my_leads.csv          # your own, results in runs/my_leads/
```

Your file needs the columns in `examples/sample_leads.csv`. It gets its own folder under `runs/`, which git ignores.

For research and reply drafts, clone the
[account dossier agent](https://github.com/cmd-siri-bot/account-dossier-agent) next to this repo:

```bash
pip install -e ../account-dossier-agent
python triage.py my_leads.csv --live 3 --dossiers 3 --budget 1.50
TRIAGE_RUN_DIR=runs/my_leads python src/approvals.py list
```

`--live` looks up at most that many unknown companies. `--dossiers` researches at most that many top companies and drafts
a reply to each lead there. Nothing is researched twice.

### What it costs

| | Per | Cost |
|---|---|---|
| Classify | 1,000 messages | $0.035 |
| Brief | 100 leads | about $0.03 |
| Live lookup | company | about $0.12 |
| Dossier, with a reply | company | $0.15 to $0.20 |

Each script has a ceiling, and a call that could cross it is refused before it is sent. Set `LLM_LEDGER_PATH` to make
several runs share one ceiling.

### Approve in Slack

Create a Slack app with Socket Mode on, the bot scope `chat:write` and an app token with `connections:write`. Put the
tokens in `.env`, then:

```bash
pip install slack_bolt
python src/slack_app.py post           # one message per waiting reply, with Approve, Edit and Reject
python src/slack_app.py serve          # listens for the buttons
```

The buttons are tested by sending Slack's payloads through the real Bolt library with the Slack API replaced. They have
not been tried in a live workspace. Without Slack, `approvals.py` does the same on the command line, and
`approvals.py export` writes approved replies to a CSV for your CRM.

## Make it yours

Meridian Software, the seller, is fictional. To change who you are and who you sell to, edit `config/icp.yaml`. It holds
the vendor, industries, sizes, countries, competitors and the signals worth a call. The dossier agent uses the same file.
Points and score thresholds are in `config/scoring_weights.csv`. `sql/tuning_queries.sql` shows which leads a change would
move before you make it.

## Tests

```bash
pip install -r requirements-dev.txt && pytest
```

No keys and no network needed. One test re-scores the 400 leads and fails if the published results no longer match the
code. To change the classifier model, see the note in `src/jev_client.py`.

## Limits

- **Nothing here has met a real inbox.** The 400 leads are generated and the difficult messages were written by a model.
  Check its first weeks on real leads by hand.
- **It scores fit, not likelihood to buy.** There is no conversion data. With some, the weights should be learned.
- **One in twenty held-out attacks got through.** See [injection resistance](docs/injection_resistance_report.md).
- **The list of sanctioned countries is a starting point**, not legal advice.
- **The company list is a snapshot.** Sizes and funding stages in `data/companies_seed.csv` are estimates from July 2026.

## How it got here

Kept because the mistakes are the useful part: the [original design](docs/phase0-design.md), the
[first error analysis](docs/error-analysis.md) and the [move to Jev](docs/jev-rebuild-notes.md), with what later turned
out to be wrong. The January 2027 review found, among others:

- Leads marked "needs review" were routed like the rest, because nothing read the mark.
- A message saying "we are hiring AP clerks" was thrown away as a job seeker.
- Scoring your own file overwrote the evaluation set.
- Around 50 of 146 briefs pitched the prospect's own product back to them.
- 12 public companies had revenue that was years out of date, and 17 had the Wikipedia article for something else. Asana
  was a yoga posture.
