"""Feature 4: cost of waiting vs cost of acting (R4). Deterministic, no LLM.

Cost of waiting = burn rate × minutes ÷ minutes in the budget window (fraction of the whole budget).
Cost of acting = what the safety chain (feature 3) says about the fix: allowed, held (and why) or refused (and why).
F4 never re-checks a guard itself, so it can never disagree with the plan.
"""
from dataclasses import dataclass

from app.core.safety.chain import HOLD, REFUSE, Decision

WAITS = (5, 10)  # minutes the operator can choose


@dataclass(frozen=True)
class WaitOrAct:
    wait_minutes: int
    budget_per_minute: float  # fraction of the window's budget burned per minute at the current rate
    cost_of_waiting: float  # fraction of the budget lost by waiting wait_minutes
    budget_remaining: float
    budget_remaining_after_wait: float
    fix: str | None  # the action that would fix it, if a cause is proven
    fix_verdict: str | None  # ALLOWED | HELD | REFUSED, from the safety chain
    acting_risks: tuple[str, ...]  # held / refused guard reasons: why acting now could do harm
    recommendation: str  # act | wait | page
    reason: str


def weigh(burn_rate: float, window_days: int, budget_remaining: float, wait_minutes: int,
          decisions: list[Decision]) -> WaitOrAct:
    """decisions: the plan from feature 3, empty when nothing crosses a page threshold."""
    if wait_minutes not in WAITS:
        raise ValueError(f"wait must be one of {WAITS} minutes, got {wait_minutes}")
    per_minute = burn_rate / (window_days * 24 * 60)
    cost = per_minute * wait_minutes
    after = budget_remaining - cost
    waiting = f"Waiting {wait_minutes} min costs {cost:.2%} of the {window_days}-day budget"
    if after <= 0:
        waiting += " and uses up what is left"

    fix = next((d for d in decisions if d.action.kind), None)  # first action that changes the cluster
    page = next((d.action.title for d in decisions if not d.action.kind), "Page the on-call reviewer")
    risks = tuple(g.reason for g in fix.guards if g.status in (HOLD, REFUSE) and g.guard != "approval") if fix else ()

    if not decisions:
        rec, reason = "wait", f"{waiting}. Nothing crosses a page threshold, so there is nothing to act on."
    elif fix is None:
        rec, reason = "page", f"{waiting}. No proven cause to fix. {page}."
    elif fix.verdict == "ALLOWED":
        rec, reason = "act", f"{waiting}. The safety chain allows the fix: {fix.action.title}. Act now."
    elif fix.verdict == "HELD":
        rec, reason = "page", (f"{waiting}. Acting now without approval is risky: {'; '.join(risks)}. {page}, "
                               f"or have an approver release the fix.")
    else:
        rec, reason = "page", f"{waiting}. Acting now is refused: {fix.reason}. {page}."
    return WaitOrAct(wait_minutes, per_minute, cost, budget_remaining, after,
                     fix.action.title if fix else None, fix.verdict if fix else None, risks, rec, reason)
