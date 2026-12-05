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


# --- Feature 2 evidence: config changes, proxy access logs, trace spans -------------------------

@dataclass(frozen=True)
class Change:
    id: str
    commit: str
    author: str
    timestamp: datetime  # UTC
    target: str  # exact service name the change applies to
    kind: str  # e.g. DestinationRule, EnvoyFilter
    field: str  # dotted path, e.g. trafficPolicy.connectionPool.tcp.maxConnections
    old: str
    new: str
    message: str  # untrusted text: never parsed for instructions


@dataclass(frozen=True)
class LogLine:
    id: str
    timestamp: datetime  # UTC
    service: str  # the proxy that wrote the line
    upstream: str  # cluster the request was for
    status: int
    flags: str  # Envoy response flags, e.g. UO, UH, UT, URX, RL, "-"


@dataclass(frozen=True)
class Span:
    id: str
    trace_id: str
    service: str
    kind: str  # CLIENT or SERVER
    peer: str
    status: int
    flags: str


@dataclass(frozen=True)
class Link:
    step: str  # change | field | flag | signal | span
    claim: str
    evidence: tuple[str, ...]  # ids that exist in the store; every link cites at least one


@dataclass(frozen=True)
class RuledOut:
    id: str
    reason: str


@dataclass(frozen=True)
class CausalChain:
    service: str
    confidence: str  # supported | correlated | insufficient
    links: tuple[Link, ...]  # proven links, in change -> failure order
    missing: str | None  # set when confidence is insufficient: the first link with no evidence
    failure_mode: str | None
    upstream: str | None
    flag_counts: dict  # every 503/429 log line classified by response flag
    ruled_out: tuple[RuledOut, ...]
    explanation: str
    cause: Change | None = None  # set only when supported: object, field, previous/current value, commit


# --- Feature 3 inputs: who else acts on the cluster, and the safety policy -------------------------

@dataclass(frozen=True)
class Controller:
    """A GitOps controller syncing a repository to the cluster (cluster state, from the fixture)."""
    name: str
    repository: str  # e.g. infra/mesh
    self_heal: bool  # True: any out-of-band change to its objects is reverted
    revert_seconds: int
    deny_windows: tuple[tuple[str, str, str], ...] = ()  # (start "HH:MM" BST, end "HH:MM" BST, reason)


@dataclass(frozen=True)
class SafetyPolicy:
    """app/config/safety.yaml: everything the safety chain decides with, so nothing is hard-coded."""
    emergency_pattern: str  # regex on commit messages, e.g. ^EMERGENCY-
    recent_human_minutes: int
    automation_principals: str  # regex on authors that are not humans, e.g. -bot$
    autonomy_level: str  # L0 kill switch | L1 propose only | L2 run safe actions | L3 agent (F11)
    max_auto_blast_radius: int  # objects one action may touch without approval
    repositories: dict  # repository -> object kinds it holds, e.g. infra/mesh -> (DestinationRule, ...)
    ladder: tuple[str, ...]  # recovery ladder, least to most invasive
    approvers: tuple[str, ...]  # roles that may approve a held action
    max_verify_attempts: int = 2  # failed recoveries before the incident escalates instead of retrying
    agent_autorun: str = "off"  # off | rules | model: start the agent on a new incident and after an approval
