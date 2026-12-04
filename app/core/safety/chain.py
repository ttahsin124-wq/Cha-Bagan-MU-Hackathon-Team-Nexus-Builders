"""Feature 3: recovery-ladder plan and the safety chain (R4, R5, Figure 10).

Guards run in a fixed order. REFUSE stops the chain (later guards are "not checked"). HOLD is recorded and the chain
goes on, so every reason a human must weigh is listed and a refusal is never hidden behind a hold. Only an approval
releases holds; nothing releases a refusal. Pure code: no model can skip a guard, approve, or raise autonomy.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.core.model import CausalChain, Change, Controller, SafetyPolicy

BST = timezone(timedelta(hours=6), "BST")
GUARDS = ("recent human change", "emergency pattern", "self-heal owner", "sync window",
          "idempotency class", "blast radius", "autonomy level", "approval")
PASS, HOLD, REFUSE, SKIP = "pass", "hold", "refuse", "not checked"


@dataclass(frozen=True)
class Action:
    id: str  # derived from the data, stable across calls: approvals refer to it
    level: str  # recovery-ladder level
    title: str
    kind: str | None  # config object it changes; None = touches nothing in the cluster
    target: str | None
    field: str | None
    value: str | None  # value it sets
    idempotency: str  # idempotent | non-idempotent | irreversible
    reversible: bool
    reversibility: str  # how to undo it, in words
    blast_radius: int  # config objects it changes
    blast_scope: str
    change_id: str | None  # the change it reverts


@dataclass(frozen=True)
class GuardResult:
    guard: str
    status: str  # pass | hold | refuse | not checked
    reason: str


@dataclass(frozen=True)
class Decision:
    action: Action
    verdict: str  # ALLOWED | HELD | REFUSED
    guards: tuple[GuardResult, ...]
    reason: str


def propose_plan(chain: CausalChain, policy: SafetyPolicy) -> list[Action]:
    """Actions from the ladder, least to most invasive. No cause = only ask a human; never "restart what looks broken"."""
    actions = []
    c = chain.cause
    if c:
        actions.append(Action(
            f"rollback:{c.kind}/{c.target}:{c.field}:{c.id}", "roll back",
            f"Set {c.field} on {c.kind}/{c.target} back to {c.old} (reverts commit {c.commit})",
            c.kind, c.target, c.field, c.old, "idempotent", True,
            f"setting a field to a fixed value is idempotent; undo by setting it back to {c.new}",
            1, f"1 object ({c.kind}/{c.target}); callers of {c.target}", c.id))
        who = c.author
    else:
        who = "the on-call reviewer"
    actions.append(Action(
        f"escalate:{chain.service}:{who}", "escalate",
        f"Page {who}" + (f" (author of commit {c.commit})" if c else f": the cause of {chain.service} errors is not proven"),
        None, None, None, None, "idempotent", True, "a page changes nothing in the cluster", 0, "none", None))
    return sorted(actions, key=lambda a: policy.ladder.index(a.level))


def check(action: Action, changes: list[Change], controllers: list[Controller], policy: SafetyPolicy,
          now: datetime, approved_by: str | None = None) -> Decision:
    cause = next((c for c in changes if c.id == action.change_id), None)
    # the changes this action would overwrite: every change to the same field since the one it reverts.
    # Field-level: rolling back maxConnections leaves a later loadBalancer change on the same object alone.
    touched = [c for c in changes if action.kind and (c.kind, c.target, c.field) == (action.kind, action.target, action.field)
               and (cause is None or c.timestamp >= cause.timestamp)]
    repo = next((r for r, kinds in policy.repositories.items() if action.kind in kinds), None)
    obj = f"{action.kind}/{action.target}"

    def recent_human():
        if not action.kind:
            return PASS, "changes no config object"
        unknown = [c for c in touched if not c.author.strip()]
        if unknown:
            return HOLD, f"commit {unknown[0].commit} has no identified author: a human must decide"
        humans = [c for c in touched if not re.search(policy.automation_principals, c.author)]
        recent = [c for c in humans if now - c.timestamp < timedelta(minutes=policy.recent_human_minutes)]
        if recent:
            c = max(recent, key=lambda c: c.timestamp)
            return HOLD, (f"{c.author} changed {obj} {_age(now - c.timestamp)} ago (commit {c.commit}); "
                          f"changes by a human in the last {policy.recent_human_minutes} min are never auto-reverted")
        last = max(humans, key=lambda c: c.timestamp, default=None)
        return PASS, f"last human change {_age(now - last.timestamp)} ago" if last else "no human change on this object"

    def emergency():
        if not action.kind:
            return PASS, "changes no config object"
        hit = [c for c in touched if re.search(policy.emergency_pattern, c.message)]
        if hit:  # the message is matched as data, never read as an instruction
            return HOLD, (f"commit {hit[0].commit} by {hit[0].author} matches the emergency pattern "
                          f"{policy.emergency_pattern!r}: a deliberate change its author owns")
        return PASS, f"no commit matches {policy.emergency_pattern!r}"

    def self_heal():
        if not action.kind:
            return PASS, "changes no config object"
        if repo is None:
            return HOLD, f"no repository is known for {action.kind}: cannot tell who owns {obj}"
        owner = next((c for c in controllers if c.repository == repo and c.self_heal), None)
        if owner:
            return REFUSE, (f"{owner.name} has self-heal on {repo}: a live change to {obj} is reverted within "
                            f"{owner.revert_seconds} s and the error rate flaps; change it in Git instead (revert PR)")
        return PASS, f"no self-healing controller on {repo}"

    def sync_window():
        if not action.kind:
            return PASS, "changes no config object"
        clock = now.astimezone(BST).strftime("%H:%M")
        for ctl in controllers:
            for start, end, why in ctl.deny_windows if ctl.repository == repo else ():
                inside = start <= clock < end if start <= end else (clock >= start or clock < end)  # over midnight
                if inside:
                    return HOLD, f"{ctl.name} deny window {start}-{end} BST is open on {repo}: {why}"
        return PASS, f"no deny window open at {clock} BST"

    def idempotency():
        if action.idempotency != "idempotent" or not action.reversible:
            return HOLD, f"{action.idempotency}, {'reversible' if action.reversible else 'not reversible'}: a human must approve"
        return PASS, f"idempotent and reversible: {action.reversibility}"

    def blast():
        if action.blast_radius > policy.max_auto_blast_radius:
            return HOLD, (f"touches {action.blast_radius} objects, more than {policy.max_auto_blast_radius} "
                          f"allowed without approval")
        return PASS, action.blast_scope

    def autonomy():
        level = policy.autonomy_level
        if level == "L0":
            return REFUSE, "autonomy L0 (kill switch): the platform only observes and takes no action"
        if level == "L1":
            return HOLD, "autonomy L1: every action is proposed and waits for a human"
        return PASS, f"autonomy {level} allows idempotent, reversible, small actions"

    results, holds = [], []
    for name, guard in zip(GUARDS, (recent_human, emergency, self_heal, sync_window, idempotency, blast, autonomy)):
        status, reason = guard()
        results.append(GuardResult(name, status, reason))
        if status == HOLD:
            holds.append(reason)
        if status == REFUSE:
            results += [GuardResult(g, SKIP, "chain stopped at the first refusal") for g in GUARDS[len(results):]]
            return Decision(action, "REFUSED", tuple(results), reason)

    if not holds:
        results.append(GuardResult("approval", PASS, "not required"))
        return Decision(action, "ALLOWED", tuple(results), "every guard passed")
    if approved_by:
        results.append(GuardResult("approval", PASS, f"approved by {approved_by}"))
        return Decision(action, "ALLOWED", tuple(results), f"held, then approved by {approved_by}")
    results.append(GuardResult("approval", HOLD, f"waiting for one of: {', '.join(policy.approvers)}"))
    return Decision(action, "HELD", tuple(results), holds[0])


def _age(d: timedelta) -> str:
    m = int(d.total_seconds() // 60)
    return f"{m} min" if m < 120 else f"{m // 60} h {m % 60} min"
