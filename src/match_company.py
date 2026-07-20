"""
match_company.py — Phase 2, part 1: resolve messy lead company text -> canonical company.

Architecture (per docs strategy doc §3):
  Normalizer -> Match agent (LLM) -> [Enrichment workers come next, part 2]

Resolution order (deterministic where possible, agentic where valuable):
  1. Domain match: work-email domain -> exact join against companies_seed.csv.
     This is the highest-signal, free, and deterministic join — no LLM needed.
     Covers ~67% of leads in the synthetic set.
  2. Fuzzy text match: for personal/edu-email leads, try the free-text `company`
     field, then fall back to extracting a company mention from the message body.
     Uses containment + similarity scoring; when two real companies are both
     plausible (e.g. "Bolt" -> Bolt Estonia vs Bolt Financial), this is flagged
     ambiguous rather than guessed — ambiguity discipline per design doc §3.
  3. LLM disambiguation: only invoked for the ambiguous bucket from step 2. Defaults to
     a local Ollama instance (free, private, no API key, no rate limit) — set LLM_BACKEND=
     anthropic + ANTHROPIC_API_KEY to use Claude instead. Without Ollama running and without
     an Anthropic key, ambiguous leads simply stay flagged for the human queue — a valid
     degraded mode, not a broken one, since "cannot resolve" beats "guessed wrong."

Caching: all match decisions are written to data/enrichment.db (SQLite) so re-runs
are free and LLM disambiguation calls (the only ones that cost money) are never repeated.

Usage: python src/match_company.py
"""

import csv
import difflib
import json
import os
import re
import sqlite3
import requests
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEED_FILE = ROOT / "data" / "companies_seed.csv"
LEADS_FILE = ROOT / "data" / "leads.csv"
LABELS_FILE = ROOT / "data" / "labels.csv"
DB_FILE = ROOT / "data" / "enrichment.db"
OUT_FILE = ROOT / "data" / "company_matches.csv"

# LLM backend for step-3 disambiguation. Three options, set via LLM_BACKEND:
#   "ollama"           (default) — free, private, no rate limit, runs on your own machine.
#                       Install: https://ollama.com, then `ollama pull llama3.2`.
#   "openai_compatible" — any provider speaking the OpenAI chat-completions wire format:
#                       Groq, OpenRouter, Gemini's compat endpoint, etc. Needs LLM_BASE_URL,
#                       LLM_MODEL, and LLM_API_KEY (if the provider requires one) env vars.
#                       e.g. Groq:  LLM_BASE_URL=https://api.groq.com/openai/v1
#                                   LLM_MODEL=llama-3.3-70b-versatile  LLM_API_KEY=gsk_...
#   "anthropic"        — Claude API. Needs ANTHROPIC_API_KEY. Paid, but highest quality
#                       if disambiguation accuracy matters more than cost.
# Without the selected backend reachable, ambiguous leads simply stay flagged for the
# human queue — a valid degraded mode, not a broken one, since "cannot resolve" beats
# "guessed wrong."
LLM_BACKEND = os.environ.get("LLM_BACKEND", "ollama").lower()
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2")

PERSONAL_DOMAINS = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com"}
EDU_DOMAINS = {"utoronto.ca", "queensu.ca", "nyu.edu", "asu.edu", "umich.edu", "berkeley.edu"}

JUNK_COMPANY_TEXT = {"", "n/a", "-", "self", "myself", "my company", "self-employed", "consulting",
                     "stealth startup", "student", "owner", "asdf"}
UNIVERSITY_RE = re.compile(r"\buniversity\b", re.IGNORECASE)

SUFFIX_RE = re.compile(
    r"\b(inc\.?|llc|co\.?|corp\.?|ltd\.?|holdings?)\b|\(we're hiring!?\)|!", re.IGNORECASE)
PAREN_RE = re.compile(r"\([^)]*\)")

# Extracts "I work at X btw" / "I'm at X" / "working at X" style mentions from message text.
MENTION_RE = re.compile(
    r"(?:i(?:'m| am)?\s+work(?:s|ing)?|i work)s?\s+at\s+([A-Z][A-Za-z0-9&.,'\- ]{1,40}?)"
    r"(?:\s+btw|\s*[.,]|\s+—|\s*\(|$)", re.IGNORECASE)

CONFIDENT_THRESHOLD = 0.72
AMBIGUOUS_MARGIN = 0.06   # if #2 candidate is within this of #1, it's a tie -> ambiguous


def clean(text: str) -> str:
    # Strip the parens themselves but keep the inner text — "Bolt (Estonia)" -> "bolt estonia",
    # not "bolt". Deleting the qualifier entirely would make it collapse to an exact match
    # against a bare "Bolt" query, silently destroying the ambiguity it's meant to preserve.
    text = PAREN_RE.sub(lambda m: m.group(0)[1:-1], text)
    text = SUFFIX_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def load_companies():
    with open(SEED_FILE, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    by_domain = {}
    collisions = []
    for r in rows:
        d = r["domain"].lower()
        if d in by_domain:
            # A domain uniquely identifies one real-world company. Two seed rows sharing
            # a domain means the data needs canonicalizing, not silent dict-overwrite —
            # keep the first occurrence, log the rest as aliases.
            collisions.append((d, by_domain[d]["company_name"], r["company_name"]))
            continue
        by_domain[d] = r
    if collisions:
        print(f"Note: {len(collisions)} domain collision(s) in companies_seed.csv, canonicalized:")
        for d, kept, dropped in collisions:
            print(f"  {d}: kept '{kept}', treated '{dropped}' as alias")
    cleaned_names = [(r["company_name"], clean(r["company_name"]), r) for r in by_domain.values()]
    return by_domain, cleaned_names


def score_candidates(text: str, cleaned_names):
    """Return candidates sorted by score desc: [(score, company_name, row), ...]"""
    ct = clean(text)
    if not ct:
        return []
    scored = []
    for name, cname, row in cleaned_names:
        ratio = difflib.SequenceMatcher(None, ct, cname).ratio()
        # containment boost: typed text is a prefix/substring of the real name
        # (e.g. "bolt" is a prefix of both "bolt estonia" and "bolt financial")
        if cname.startswith(ct) or ct.startswith(cname):
            ratio = max(ratio, 0.80)
        scored.append((ratio, name, row))
    scored.sort(key=lambda x: -x[0])
    return scored


def extract_mention(message: str) -> str | None:
    m = MENTION_RE.search(message)
    return m.group(1).strip() if m else None


def resolve(lead, by_domain, cleaned_names, db):
    email = lead["email"].lower()
    domain = email.split("@")[1]
    company_text = lead["company"].strip()

    # --- Step 1: domain match (deterministic, free) ---
    if domain not in PERSONAL_DOMAINS and domain not in EDU_DOMAINS:
        if domain in by_domain:
            row = by_domain[domain]
            return dict(matched_company=row["company_name"], method="domain_exact",
                       confidence=1.0, flagged=False, is_competitor=row["is_competitor"] == "TRUE")
        # work-looking domain not in our seed universe at all — genuinely unknown company
        return dict(matched_company="UNRESOLVABLE", method="unknown_domain",
                   confidence=0.0, flagged=True, is_competitor=False)

    # --- Step 2: fuzzy text match (personal/edu email — no domain signal) ---
    candidate_text = company_text if (company_text.lower() not in JUNK_COMPANY_TEXT
                                      and not UNIVERSITY_RE.search(company_text)) else None
    source = "company_field"
    if not candidate_text:
        candidate_text = extract_mention(lead["message"])
        source = "message_mention"
    if not candidate_text:
        return dict(matched_company="UNRESOLVABLE", method="no_signal",
                   confidence=0.0, flagged=False, is_competitor=False)

    scored = score_candidates(candidate_text, cleaned_names)
    if not scored or scored[0][0] < 0.45:
        return dict(matched_company="UNRESOLVABLE", method=f"fuzzy_no_match:{source}",
                   confidence=scored[0][0] if scored else 0.0, flagged=False, is_competitor=False)

    top_score, top_name, top_row = scored[0]
    second_score = scored[1][0] if len(scored) > 1 else 0.0

    if top_score >= CONFIDENT_THRESHOLD and (top_score - second_score) > AMBIGUOUS_MARGIN:
        return dict(matched_company=top_name, method=f"fuzzy_confident:{source}",
                   confidence=round(top_score, 3), flagged=False,
                   is_competitor=top_row["is_competitor"] == "TRUE")

    # --- Step 3: ambiguous — try LLM disambiguation if a key is available, else flag ---
    tied = [c for c in scored if (top_score - c[0]) <= AMBIGUOUS_MARGIN]
    llm_result = try_llm_disambiguation(lead, candidate_text, tied, db)
    if llm_result:
        return llm_result

    return dict(matched_company="AMBIGUOUS", method=f"fuzzy_ambiguous:{source}",
               confidence=round(top_score, 3), flagged=True, is_competitor=False,
               candidates=[c[1] for c in tied[:3]])


def _build_disambiguation_prompt(lead, candidate_text, options):
    return (
        f"A sales lead typed their company as: {candidate_text!r}\n"
        f"Lead context — title: {lead['title']!r}, country: {lead['country']!r}, "
        f"message: {lead['message']!r}\n\n"
        f"Candidate companies (from fuzzy text match, genuinely ambiguous): {options}\n\n"
        f"Pick the single best match from the candidate list, using any disambiguating "
        f"context in the title/message/country. If you cannot confidently pick one, say so.\n"
        f"Respond ONLY with JSON, no other text: "
        f'{{"match": "<exact candidate string>" or null, "confidence": <0-1 float>, '
        f'"reason": "<one sentence>"}}'
    )


def _call_ollama(prompt: str) -> dict | None:
    """Ollama's /api/chat with format='json' forces valid JSON output — no markdown-fence
    stripping needed, unlike most hosted chat APIs."""
    try:
        resp = requests.post(
            f"{OLLAMA_HOST}/api/chat",
            json={"model": OLLAMA_MODEL, "messages": [{"role": "user", "content": prompt}],
                 "format": "json", "stream": False},
            timeout=30,
        )
        resp.raise_for_status()
        return json.loads(resp.json()["message"]["content"])
    except requests.exceptions.ConnectionError:
        print(f"  [ollama unreachable at {OLLAMA_HOST} — is `ollama serve` running and has "
              f"`{OLLAMA_MODEL}` been pulled? falling back to human-review flag]")
        return None
    except Exception as e:
        print(f"  [ollama call failed: {e}]")
        return None


def _call_openai_compatible(prompt: str) -> dict | None:
    """Works with Groq, OpenRouter, or any other provider on the standard OpenAI
    chat-completions wire format — same request shape as Ollama's OpenAI-compat mode,
    just a different base URL/model/key. See LLM_BACKEND comment above for examples."""
    base_url = os.environ.get("LLM_BASE_URL")
    model = os.environ.get("LLM_MODEL")
    api_key = os.environ.get("LLM_API_KEY", "")
    if not base_url or not model:
        print("  [LLM_BACKEND=openai_compatible requires LLM_BASE_URL and LLM_MODEL env vars]")
        return None
    try:
        resp = requests.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            json={"model": model, "messages": [{"role": "user", "content": prompt}],
                 "response_format": {"type": "json_object"}},
            timeout=30,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        return json.loads(content)
    except Exception as e:
        print(f"  [openai_compatible call to {base_url} failed: {e}]")
        return None


def _call_anthropic(prompt: str) -> dict | None:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("  [LLM_BACKEND=anthropic requires ANTHROPIC_API_KEY]")
        return None
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=api_key)
        resp = client.messages.create(
            model="claude-sonnet-4-6", max_tokens=200,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = resp.content[0].text.strip().strip("`").removeprefix("json").strip()
        return json.loads(raw)
    except Exception as e:
        print(f"  [anthropic call failed: {e}]")
        return None


_BACKENDS = {"ollama": _call_ollama, "openai_compatible": _call_openai_compatible,
            "anthropic": _call_anthropic}


def try_llm_disambiguation(lead, candidate_text, tied_candidates, db):
    """Only called for genuinely ambiguous fuzzy matches. Dispatches to whichever
    backend LLM_BACKEND selects (default: ollama). Cached in SQLite so repeat runs
    never re-pay for the same disambiguation — matters most for paid backends, but
    free ones benefit too since it makes reruns instant."""
    if len(tied_candidates) < 2:
        return None

    cache_key = f"{LLM_BACKEND}:{lead['lead_id']}:{candidate_text}"
    cached = db.execute("SELECT result FROM llm_cache WHERE cache_key = ?", (cache_key,)).fetchone()
    if cached:
        return json.loads(cached[0])

    call = _BACKENDS.get(LLM_BACKEND)
    if call is None:
        print(f"  [unknown LLM_BACKEND={LLM_BACKEND!r}, must be one of {list(_BACKENDS)}]")
        return None

    options = [c[1] for c in tied_candidates[:4]]
    prompt = _build_disambiguation_prompt(lead, candidate_text, options)
    parsed = call(prompt)
    if parsed is None:
        return None  # backend unreachable/failed -> caller flags for human review

    if parsed.get("match") in options:
        result = dict(matched_company=parsed["match"], method=f"llm_disambiguation:{LLM_BACKEND}",
                      confidence=parsed.get("confidence", 0.5), flagged=False,
                      is_competitor=False, llm_reason=parsed.get("reason", ""))
    else:
        result = dict(matched_company="AMBIGUOUS", method=f"llm_disambiguation_declined:{LLM_BACKEND}",
                      confidence=0.0, flagged=True, is_competitor=False,
                      candidates=options, llm_reason=parsed.get("reason", ""))
    db.execute("INSERT OR REPLACE INTO llm_cache (cache_key, result) VALUES (?, ?)",
              (cache_key, json.dumps(result)))
    db.commit()
    return result


def init_db():
    conn = sqlite3.connect(DB_FILE)
    conn.execute("""CREATE TABLE IF NOT EXISTS llm_cache (
        cache_key TEXT PRIMARY KEY, result TEXT, fetched_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS company_matches (
        lead_id TEXT PRIMARY KEY, matched_company TEXT, method TEXT,
        confidence REAL, flagged INTEGER, fetched_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    conn.commit()
    return conn


def main():
    by_domain, cleaned_names = load_companies()
    leads = list(csv.DictReader(open(LEADS_FILE, newline="", encoding="utf-8")))
    db = init_db()

    if LLM_BACKEND == "ollama":
        print(f"LLM backend: ollama ({OLLAMA_MODEL} @ {OLLAMA_HOST}). If it's not running, "
              f"ambiguous cases will be flagged for human review instead of disambiguated.\n")
    elif LLM_BACKEND == "openai_compatible":
        print(f"LLM backend: openai_compatible (model={os.environ.get('LLM_MODEL', 'NOT SET')}, "
              f"base_url={os.environ.get('LLM_BASE_URL', 'NOT SET')})\n")
    elif LLM_BACKEND == "anthropic":
        state = "set" if os.environ.get("ANTHROPIC_API_KEY") else "NOT set"
        print(f"LLM backend: anthropic (ANTHROPIC_API_KEY {state})\n")
    else:
        print(f"LLM backend: unknown ({LLM_BACKEND!r}) — ambiguous cases will be flagged "
              f"for human review. Set LLM_BACKEND to ollama, openai_compatible, or anthropic.\n")

    results = []
    for lead in leads:
        r = resolve(lead, by_domain, cleaned_names, db)
        r["lead_id"] = lead["lead_id"]
        results.append(r)
        db.execute(
            "INSERT OR REPLACE INTO company_matches (lead_id, matched_company, method, confidence, flagged) "
            "VALUES (?, ?, ?, ?, ?)",
            (lead["lead_id"], r["matched_company"], r["method"], r["confidence"], int(r["flagged"])),
        )
    db.commit()

    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["lead_id", "matched_company", "method", "confidence", "flagged"])
        w.writeheader()
        for r in results:
            w.writerow({k: r[k] for k in ["lead_id", "matched_company", "method", "confidence", "flagged"]})

    # --- Validate against labels.csv ground truth ---
    labels = {r["lead_id"]: r for r in csv.DictReader(open(LABELS_FILE))}
    resolvable = [r for r in results if labels[r["lead_id"]]["true_company"] != "UNRESOLVABLE"]
    correct = sum(1 for r in resolvable if r["matched_company"] == labels[r["lead_id"]]["true_company"])
    wrong_guess = [r for r in resolvable if r["matched_company"] not in
                  (labels[r["lead_id"]]["true_company"], "UNRESOLVABLE", "AMBIGUOUS")]
    flagged_but_resolvable = [r for r in resolvable if r["flagged"]]

    print(f"Matched {len(results)} leads -> {OUT_FILE}")
    print(f"Cache/log -> {DB_FILE}\n")
    print(f"Resolvable leads (true_company != UNRESOLVABLE): {len(resolvable)}")
    print(f"  Correct matches:        {correct} ({correct/len(resolvable)*100:.1f}%)")
    print(f"  Wrong guesses:          {len(wrong_guess)} ({len(wrong_guess)/len(resolvable)*100:.1f}%)")
    print(f"  Flagged (not guessed):  {len(flagged_but_resolvable)} ({len(flagged_but_resolvable)/len(resolvable)*100:.1f}%)")
    if wrong_guess:
        print(f"\n  Wrong-guess examples (first 5):")
        for r in wrong_guess[:5]:
            print(f"    {r['lead_id']}: guessed '{r['matched_company']}', true was "
                  f"'{labels[r['lead_id']]['true_company']}' [{r['method']}]")

    from collections import Counter
    print(f"\nMethod breakdown: {dict(Counter(r['method'] for r in results))}")


if __name__ == "__main__":
    main()
