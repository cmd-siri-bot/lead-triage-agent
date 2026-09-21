"""
llm_backends.py — shared multi-backend LLM calling logic.

Used by match_company.py (company disambiguation) and generate_briefs.py
(triage-brief generation). classify_leads.py used this for intent
classification through Phase 4; as of Phase 5 it calls TypeSafe AI's Jev
instead (see jev_client.py / jev_qualify.py) and no longer imports this
module — see docs/jev-rebuild-notes.md. Three backends, selected via
LLM_BACKEND env var:
  "ollama"           (default) — free, private, local. `ollama pull llama3.2` first.
  "openai_compatible" — Groq, OpenRouter, or anything on the standard chat-completions
                       wire format. Needs LLM_BASE_URL, LLM_MODEL, LLM_API_KEY.
  "anthropic"        — Claude API. Needs ANTHROPIC_API_KEY.

Without the selected backend reachable, callers get None back and should degrade
gracefully (flag for human review, fall back to a deterministic classifier, etc.)
rather than crash — "cannot resolve" beats "guessed wrong" or "pipeline crashed."
"""

import json
import os

import requests

LLM_BACKEND = os.environ.get("LLM_BACKEND", "ollama").lower()
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2")


def call_ollama(prompt: str) -> dict | None:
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
             f"`{OLLAMA_MODEL}` been pulled?]")
        return None
    except Exception as e:
        print(f"  [ollama call failed: {e}]")
        return None


def call_openai_compatible(prompt: str) -> dict | None:
    """Works with Groq, OpenRouter, or any other provider on the standard OpenAI
    chat-completions wire format — same request shape as Ollama's, just a different
    base URL/model/key."""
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


def call_anthropic(prompt: str) -> dict | None:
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


BACKENDS = {"ollama": call_ollama, "openai_compatible": call_openai_compatible,
           "anthropic": call_anthropic}


def call_llm(prompt: str) -> dict | None:
    """Dispatches to whichever backend LLM_BACKEND selects. Returns None on any
    failure — callers must handle that as a graceful-degradation signal, not an error."""
    call = BACKENDS.get(LLM_BACKEND)
    if call is None:
        print(f"  [unknown LLM_BACKEND={LLM_BACKEND!r}, must be one of {list(BACKENDS)}]")
        return None
    return call(prompt)


def backend_status_message() -> str:
    """Human-readable line describing the active backend, for scripts to print at startup."""
    if LLM_BACKEND == "ollama":
        return f"LLM backend: ollama ({OLLAMA_MODEL} @ {OLLAMA_HOST})"
    if LLM_BACKEND == "openai_compatible":
        return (f"LLM backend: openai_compatible (model={os.environ.get('LLM_MODEL', 'NOT SET')}, "
               f"base_url={os.environ.get('LLM_BASE_URL', 'NOT SET')})")
    if LLM_BACKEND == "anthropic":
        state = "set" if os.environ.get("ANTHROPIC_API_KEY") else "NOT set"
        return f"LLM backend: anthropic (ANTHROPIC_API_KEY {state})"
    return f"LLM backend: unknown ({LLM_BACKEND!r})"
