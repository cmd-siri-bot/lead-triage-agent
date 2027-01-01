"""The only place this repo touches the account dossier agent. It is optional:

    pip install -e ../account-dossier-agent

It gets this repo's ICP file, so both agents always work from the same one. Finished
dossiers go into this run's folder. Its sources are kept and shared between runs.
"""

import os
from contextlib import contextmanager
from functools import lru_cache

import paths


class NotInstalled(RuntimeError):
    def __str__(self):
        return ("this step needs the account dossier agent: clone it next to this repo, then "
                "pip install -e ../account-dossier-agent")


@lru_cache(maxsize=1)
def pipeline():
    os.environ["DOSSIER_ICP_PATH"] = str(paths.ICP)
    os.environ["DOSSIER_DB_PATH"] = str(paths.DOSSIER_DB)
    os.environ["DOSSIER_OUT_DIR"] = str(paths.RUN / "dossiers")
    try:
        from dossier_agent import pipeline as module
    except ImportError as e:
        raise NotInstalled from e
    return module


class Budget:
    """Adds up what the dossier agent really spent, including on calls that failed half way."""

    def __init__(self, usd: float):
        self.usd, self.spent = usd, 0.0

    def remaining(self) -> float | None:
        """None when LLM_LEDGER_PATH is set: that file already caps every tool that shares it."""
        return None if os.environ.get("LLM_LEDGER_PATH") else max(0.0, self.usd - self.spent)

    @contextmanager
    def metered(self, fresh_ledger: bool = True):
        """`fresh_ledger` is for calls that start their own ledger: run() and profile_company()."""
        pipeline()
        from dossier_agent import llm
        before = 0.0 if fresh_ledger and not os.environ.get("LLM_LEDGER_PATH") else llm.ledger().spent()
        try:
            yield
        finally:
            self.spent += max(0.0, llm.ledger().spent() - before)


def one_line(text: str | None, limit: int = 80) -> str:
    """Form text on its way into a research prompt: one short line, not a place to write a paragraph."""
    return " ".join((text or "").split())[:limit]
