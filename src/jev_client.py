"""
jev_client.py — thin wrapper around TypeSafe AI's Jev model (System One).

Jev replaces the free-text "prompt an LLM, parse hopeful JSON" step that
classify_intent_llm() used to run through llm_backends.py. Instead of a chat
completion, this calls system_one() with a state dict and a set of typed
Noul/Choice/Score questions and gets back typed answers with confidence —
no markdown-fence stripping, no json.loads(), no retry-on-malformed-response.

Auth: TYPESAFE_API_KEY in the environment (loaded from .env if present — see
.env.example).

Model: pinned via TYPESAFE_MODEL. Pin a specific version (e.g. "jev-1.13.0")
before relying on this outside active development — jev-latest moves when
TypeSafe ships a new release, and a confidence threshold tuned against one
version can drift under another.
"""

import os

from dotenv import load_dotenv
from typesafe_sdk import TypeSafeClient

load_dotenv()

DEFAULT_MODEL = os.environ.get("TYPESAFE_MODEL", "jev-latest")

_client: TypeSafeClient | None = None


def get_client() -> TypeSafeClient:
    global _client
    if _client is None:
        api_key = os.environ.get("TYPESAFE_API_KEY")
        if not api_key:
            raise RuntimeError(
                "TYPESAFE_API_KEY is not set. Add it to .env (see .env.example) — "
                "get a key at https://console.typesafe.ai/"
            )
        _client = TypeSafeClient(api_key=api_key, model=DEFAULT_MODEL)
    return _client


def backend_status_message() -> str:
    configured = "set" if os.environ.get("TYPESAFE_API_KEY") else "NOT set"
    return f"Jev backend: model={DEFAULT_MODEL} (TYPESAFE_API_KEY {configured})"
