"""Spend ledger with a hard ceiling.

Every Claude call is priced twice: a worst case before it is sent (refused if it
could cross the ceiling) and the real cost from `response.usage` afterwards.
With a ledger file, separate runs share one ceiling.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

# USD per million tokens (input, output), from the Claude pricing page, 2027-01-01.
# Cache writes bill at 1.25x input. Cache reads are priced here at 10% of input,
# the Haiku rate. Sonnet and Opus 5.6 charge 5%, so for them this rounds up.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-6": (2.00, 10.00),
    "claude-opus-5-6": (4.00, 20.00),
    "claude-fable-5-2": (8.00, 40.00),
}
HAIKU_LONG_PROMPT = (0.50, 2.50)  # claude-haiku-5-5 above 100K prompt tokens
HAIKU_LONG_THRESHOLD = 100_000
WEB_SEARCH_USD = 0.01
UNKNOWN_MODEL_PRICE = (8.00, 40.00)  # price an unknown model at the top rate, never at zero


class BudgetExceeded(RuntimeError):
    """Raised before a call is sent when it could push spend past the ceiling."""


def price(model: str, prompt_tokens: int) -> tuple[float, float]:
    if model == "claude-haiku-5-5" and prompt_tokens > HAIKU_LONG_THRESHOLD:
        return HAIKU_LONG_PROMPT
    return PRICES.get(model, UNKNOWN_MODEL_PRICE)


def cost_of(model: str, usage) -> float:
    get = lambda name: getattr(usage, name, None) or 0  # noqa: E731
    fresh, written, read = (
        get("input_tokens"), get("cache_creation_input_tokens"), get("cache_read_input_tokens"))
    p_in, p_out = price(model, fresh + written + read)
    tokens = (fresh + 1.25 * written + 0.10 * read) * p_in + get("output_tokens") * p_out
    server = getattr(usage, "server_tool_use", None)
    searches = (getattr(server, "web_search_requests", None) or 0) if server else 0
    return tokens / 1_000_000 + searches * WEB_SEARCH_USD


class Ledger:
    def __init__(self, ceiling_usd: float, path: str | Path | None = None):
        self.ceiling = ceiling_usd
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._spent = 0.0
        self._reserved = 0.0
        self.calls: list[dict] = []

    def spent(self) -> float:
        if self.path and self.path.exists():
            return sum(json.loads(line)["usd"] for line in self.path.read_text().splitlines() if line)
        return self._spent

    def reserve(self, model: str, prompt_chars: int, max_tokens: int, extra_usd: float = 0.0) -> float:
        prompt_tokens = prompt_chars // 3  # about 3 chars a token is a deliberate over-count
        p_in, p_out = price(model, prompt_tokens)
        worst = (prompt_tokens * p_in + max_tokens * p_out) / 1_000_000 + extra_usd
        with self._lock:
            committed = self.spent() + self._reserved
            if committed + worst > self.ceiling:
                raise BudgetExceeded(
                    f"refusing a {model} call: ${committed:.3f} spent or reserved, this call could cost "
                    f"${worst:.3f}, and the ceiling is ${self.ceiling:.2f}"
                )
            self._reserved += worst
        return worst

    def release(self, reserved: float) -> None:
        with self._lock:
            self._reserved = max(0.0, self._reserved - reserved)

    def record(self, model: str, usage, purpose: str) -> float:
        usd = cost_of(model, usage)
        entry = {
            "ts": round(time.time()), "model": model, "purpose": purpose, "usd": round(usd, 6),
            "input_tokens": getattr(usage, "input_tokens", 0) or 0,
            "cache_write_tokens": getattr(usage, "cache_creation_input_tokens", 0) or 0,
            "cache_read_tokens": getattr(usage, "cache_read_input_tokens", 0) or 0,
            "output_tokens": getattr(usage, "output_tokens", 0) or 0,
        }
        with self._lock:
            self._spent += usd
            self.calls.append(entry)
            if self.path:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a") as f:
                    f.write(json.dumps(entry) + "\n")
        return usd
