"""TypeSafe client for Jev.

The model is pinned. `jev-latest` moves when TypeSafe ships a release, and the thresholds
in classify_leads.py were set on one version. To move: change MODEL, run eval/run_eval.py
on the dev split, adjust the thresholds, then check the held-out split once.
"""

import os
import threading

from typesafe_sdk import TypeSafeClient

import paths  # noqa: F401  (loads .env)

MODEL = os.environ.get("TYPESAFE_MODEL") or "jev-1.16.0"

_local = threading.local()


def get_client() -> TypeSafeClient:
    if not hasattr(_local, "client"):
        key = os.environ.get("TYPESAFE_API_KEY")
        if not key:
            raise RuntimeError("TYPESAFE_API_KEY is not set. Add it to .env, from https://console.typesafe.ai/")
        _local.client = TypeSafeClient(api_key=key, model=MODEL)
    return _local.client


def backend_status_message() -> str:
    return f"Jev: {MODEL} (TYPESAFE_API_KEY {'set' if os.environ.get('TYPESAFE_API_KEY') else 'NOT set'})"
