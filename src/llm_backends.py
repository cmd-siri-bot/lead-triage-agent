"""One function for the two places that need written language: telling apart two companies
with the same name, and writing briefs. Intent classification uses Jev instead.

  anthropic          Claude. Used when ANTHROPIC_API_KEY is set
  ollama             a local model, free and private. Used otherwise
  openai_compatible  Groq, OpenRouter and similar. Needs LLM_BASE_URL, LLM_MODEL, LLM_API_KEY

LLM_BACKEND overrides the choice. Answers must match a JSON schema. On any failure callers
get None and take the safe path: a person looks at it, or the lead goes without a brief.
"""

import json
import os

import requests

import paths  # noqa: F401  (loads .env)
import spend

BACKEND = os.environ.get("LLM_BACKEND", "").lower() or (
    "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "ollama")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL") or "claude-haiku-5-5"
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2")
BUDGET_USD = float(os.environ.get("TRIAGE_BUDGET_USD", "1.00"))

ledger = spend.Ledger(BUDGET_USD, os.environ.get("LLM_LEDGER_PATH") or None)
_client = None


def model_name() -> str:
    """Part of every cache key, so changing model never serves the old model's answer."""
    return {"anthropic": ANTHROPIC_MODEL, "ollama": OLLAMA_MODEL}.get(BACKEND, os.environ.get("LLM_MODEL", ""))


def _anthropic(system: str, user: str, schema: dict, purpose: str, model: str | None, max_tokens: int) -> dict:
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.Anthropic(max_retries=4)
    model = model or ANTHROPIC_MODEL
    for attempt in (1, 2):
        held = ledger.reserve(model, len(system) + len(user), max_tokens)
        try:
            r = _client.messages.create(
                model=model, max_tokens=max_tokens, system=system, messages=[{"role": "user", "content": user}],
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}})
            ledger.record(model, r.usage, purpose)
        finally:
            ledger.release(held)
        if r.stop_reason == "end_turn":
            return json.loads([b.text for b in r.content if b.type == "text"][-1])
        if attempt == 1 and r.stop_reason == "max_tokens":
            max_tokens *= 2
        elif r.stop_reason != "schema_enforcement_failed":
            break
    raise RuntimeError(f"{model} stopped with {r.stop_reason!r}")


def _ollama(system: str, user: str, schema: dict) -> dict:
    r = requests.post(f"{OLLAMA_HOST}/api/chat", timeout=120, json={
        "model": OLLAMA_MODEL, "stream": False, "format": schema,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])


def _openai_compatible(system: str, user: str, schema: dict) -> dict:
    key = os.environ.get("LLM_API_KEY", "")
    r = requests.post(
        f"{os.environ['LLM_BASE_URL'].rstrip('/')}/chat/completions", timeout=120,
        headers={"Authorization": f"Bearer {key}"} if key else {},
        json={"model": os.environ["LLM_MODEL"], "response_format": {"type": "json_object"}, "messages": [
            {"role": "system", "content": f"{system}\n\nAnswer with JSON matching this schema: {json.dumps(schema)}"},
            {"role": "user", "content": user}]})
    r.raise_for_status()
    return json.loads(r.json()["choices"][0]["message"]["content"])


def call_llm(system: str, user: str, schema: dict, purpose: str, model: str | None = None,
             max_tokens: int = 4_000) -> dict | None:
    try:
        if BACKEND == "anthropic":
            out = _anthropic(system, user, schema, purpose, model, max_tokens)
        elif BACKEND == "ollama":
            out = _ollama(system, user, schema)
        elif BACKEND == "openai_compatible":
            out = _openai_compatible(system, user, schema)
        else:
            raise ValueError(f"unknown LLM_BACKEND {BACKEND!r}")
    except Exception as e:
        print(f"  [{purpose}: {BACKEND} call failed: {type(e).__name__}: {e}]")
        return None
    if not isinstance(out, dict) or not set(schema["required"]) <= out.keys():
        print(f"  [{purpose}: {BACKEND} answer is missing fields]")
        return None
    return out


def backend_status_message() -> str:
    return f"LLM: {BACKEND} ({model_name() or 'no model set'})"
