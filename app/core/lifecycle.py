"""Incident lifecycle (Section 10, Figure 5): a state machine folded from the append-only event history.

The state is never stored: it is recomputed from events (event sourcing), so history is the single source of truth.
Commands check `require(state, target)` before they write; an invalid move is a 409 that names the current state.
"""
from dataclasses import dataclass, field

TRANSITIONS = {  # exactly the statement's Figure 5 (ADR 0001): no shortcuts
    "DETECTED": {"ATTRIBUTING"},
    "ATTRIBUTING": {"ATTRIBUTED", "NEEDS_REVIEW"},
    "ATTRIBUTED": {"PLANNING"},
    "NEEDS_REVIEW": {"ATTRIBUTING"},  # a reviewer supplies input
    "PLANNING": {"AWAITING_APPROVAL", "EXECUTING", "ESCALATED"},
    "AWAITING_APPROVAL": {"EXECUTING", "NEEDS_REVIEW"},  # approval, or rejection
    "EXECUTING": {"VERIFYING", "ESCALATED"},
    "VERIFYING": {"RESOLVED", "PLANNING", "ESCALATED"},
    "RESOLVED": {"ATTRIBUTING"},  # reopen
    "ESCALATED": {"PLANNING"},  # a human resumes ownership
}

# event type -> state it moves the incident to (events not listed record facts and leave the state alone)
EVENT_STATE = {
    "cause_attributed": "ATTRIBUTED", "cause_declined": "NEEDS_REVIEW",
    "plan_proposed": "PLANNING", "approval_requested": "AWAITING_APPROVAL", "plan_rejected": "NEEDS_REVIEW",
    "action_submitted": "EXECUTING", "action_executed": "VERIFYING",
    "recovery_verified": "VERIFYING", "recovery_failed": "PLANNING",
    "incident_escalated": "ESCALATED", "incident_resumed": "PLANNING",
    "incident_closed": "RESOLVED", "incident_reopened": "ATTRIBUTING",
}


class InvalidTransition(Exception):
    def __init__(self, current: str, target: str):
        super().__init__(f"cannot move from {current} to {target}")
        self.current, self.target = current, target


@dataclass
class Incident:
    state: str = "DETECTED"
    verified: dict | None = None  # the recovery_verified note since the last execution, if any
    failed_attempts: int = 0  # recovery_failed since the last resume or reopen
    closures: list = field(default_factory=list)  # every closure ever recorded; a reopen keeps them
    last_executed: dict | None = None


def fold(events: list[dict]) -> Incident:
    inc = Incident()
    for e in events:
        kind, note = e["event_type"], e["note"]
        inc.state = EVENT_STATE.get(kind, inc.state)
        if kind == "action_executed":
            inc.last_executed, inc.verified = note, None
        elif kind == "recovery_verified":
            inc.verified = note
        elif kind == "recovery_failed":
            inc.failed_attempts += 1
        elif kind in ("incident_resumed", "incident_reopened"):
            inc.failed_attempts, inc.verified = 0, None
        elif kind == "incident_closed":
            inc.closures.append(e)
    return inc


def require(current: str, target: str) -> None:
    """Staying in the same state (re-recording a plan, verifying again) is not a transition."""
    if current != target and target not in TRANSITIONS[current]:
        raise InvalidTransition(current, target)


def verify(action: dict, live_value: str | None, total: int, errors: int, objective: float) -> dict:
    """R5: recovery is observed, not assumed. Cause removed and symptom resolved are judged separately:
    a rollback can land (cause removed) while the indicator stays down (the prior revision is also broken)."""
    sli = 1 - errors / total if total else 0.0
    cause_removed = action.get("kind") is None or live_value == action.get("value")
    return {"cause_removed": cause_removed, "symptom_resolved": total > 0 and sli >= objective,
            "live_value": live_value, "expected_value": action.get("value"),
            "sli_after": sli, "objective": objective, "requests_after": total, "errors_after": errors}
