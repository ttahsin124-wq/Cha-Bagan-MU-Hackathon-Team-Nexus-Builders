"""Driven ports the core depends on. Adapters implement them (hexagonal architecture, Section 19)."""
from datetime import datetime
from typing import Protocol

from app.core.model import Change, Controller, LogLine, MetricSample, Request, Span


class ObservationStore(Protocol):
    def window(self, scenario: str) -> tuple[datetime, datetime] | None: ...
    def requests(self, scenario: str) -> list[Request]: ...
    def metrics(self, scenario: str) -> list[MetricSample]: ...


class AuditStore(Protocol):
    def append_event(self, entity_id: str, event_type: str, actor: str, note: dict) -> dict: ...
    def events(self, entity_id: str) -> list[dict]: ...


class EvidenceStore(Protocol):
    """Feature 2 and 3 evidence: config changes, proxy access logs, trace spans, GitOps controllers."""
    def changes(self, scenario: str) -> list[Change]: ...
    def logs(self, scenario: str) -> list[LogLine]: ...
    def spans(self, scenario: str) -> list[Span]: ...
    def controllers(self, scenario: str) -> list[Controller]: ...  # feature 3: who else writes to the cluster
    def pods(self, scenario: str) -> list[dict]: ...  # feature 8: replica readiness (optional)


class ActionStore(Protocol):
    """R5: actions keyed by idempotency key, each with an outbox row the worker drains exactly once."""
    def action_by_key(self, key: str) -> dict | None: ...
    def submit_action(self, entity_id: str, scenario: str, key: str, action: dict, actor: str) -> dict: ...
    def pending_outbox(self) -> list[dict]: ...
    def complete_outbox(self, seq: int, events: list[tuple[str, str, str, dict]]) -> bool: ...


class Remediation(Protocol):
    """The cluster the platform changes. Every apply must be idempotent: setting a field to a value twice is one change."""
    def apply(self, scenario: str, action: dict) -> dict: ...
    def live_value(self, scenario: str, kind: str, target: str, field: str) -> str | None: ...
    def observe(self, scenario: str) -> tuple[int, int] | None: ...  # (requests, errors) after the last change


class Clock(Protocol):
    """Every age (e.g. "changed 22 min ago") is measured from this, never from the wall clock directly."""
    def now(self, scenario: str) -> datetime: ...


class ReasoningError(Exception):
    """The reasoning adapter gave no usable answer (network, timeout, not JSON, circuit open): fall back to rules."""


class Reasoner(Protocol):
    """A model that PROPOSES an attribution from an evidence bundle. It never writes state and never approves:
    app/core/attribution/guard.py decides what is believed. Returns (answer, meta: model, ms, tokens)."""
    name: str
    model: str

    def propose_attribution(self, service: str, bundle: dict) -> tuple[dict, dict]: ...

    def next_step(self, goal: str, tools: dict, history: list[dict]) -> tuple[dict, dict]:
        """The bounded agent's next tool call (app/core/agent/loop.py checks it before anything runs)."""

    def status(self) -> dict: ...
