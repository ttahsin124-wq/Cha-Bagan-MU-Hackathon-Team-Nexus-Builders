"""Domain records. Pure Python: no framework imports (see tests/test_architecture.py)."""
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Request:
    id: str
    timestamp: datetime  # always UTC
    route: str
    service: str
    outcome: str
    attempt_number: int
    is_canary: bool
    mesh_rejected: bool
    latency_ms: int

    @property
    def good(self) -> bool:
        return self.outcome == "success"


@dataclass(frozen=True)
class MetricSample:
    id: str
    name: str
    labels: dict
    value: float


@dataclass(frozen=True)
class Tier:
    name: str
    long_seconds: int
    short_seconds: int
    threshold: float


@dataclass(frozen=True)
class SloPolicy:
    service: str
    objective: float
    window_days: int
    exclusions: tuple[str, ...]
    tiers: tuple[Tier, ...]
    assume_clean_history: bool
