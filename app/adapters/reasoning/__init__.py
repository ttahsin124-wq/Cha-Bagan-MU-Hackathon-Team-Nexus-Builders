import os

from app.adapters.reasoning.fault import FaultReasoner
from app.adapters.reasoning.llm import BASE_URL, DEFAULT_MODEL, NimReasoner


def make_reasoner(kind: str | None = None):
    """REASONING_ADAPTER=llm | rules | fault. Default: llm when NVIDIA_API_KEY is set, else rules.
    rules returns None: the deterministic attribution in app/core/attribution/attribute.py is used alone."""
    kind = (kind or os.environ.get("REASONING_ADAPTER") or ("llm" if os.environ.get("NVIDIA_API_KEY") else "rules")).lower()
    if kind == "rules":
        return None
    if kind == "fault":
        return FaultReasoner()
    if kind == "llm":
        key = os.environ.get("NVIDIA_API_KEY")
        if not key:
            raise ValueError("REASONING_ADAPTER=llm needs NVIDIA_API_KEY (put it in .env, see .env.example)")
        return NimReasoner(key, os.environ.get("NIM_MODEL", DEFAULT_MODEL), os.environ.get("NIM_BASE_URL", BASE_URL))
    raise ValueError(f"REASONING_ADAPTER must be llm, rules or fault, not {kind!r}")
