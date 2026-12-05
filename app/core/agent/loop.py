"""Feature 11: the bounded agent (R15, R16). A planner (model, rules or a faulty model) picks the next tool; this
code decides whether the call may run. Pure Python: no framework, no network.

Bounds, all outside the model:
- only allowlisted tools, each with a typed argument schema; anything else is blocked and recorded
- every write tool is a dry run: the agent proposes, it never changes incident state or the cluster
- act tools exist only at L3. They call the same commands a human uses (attribution, plan, action submit), so the
  same validation, idempotency key and safety chain decide; their content is computed by code, never by the model.
  There is no approve tool: a HELD action waits for a human approver at every level.
- open_revert_pr needs autonomy L3; L0 (kill switch) stops the run before its next step
- budgets: steps, executed tool calls, tokens, seconds; the same call twice is a loop -> escalate
Every step is recorded in the trajectory: input digest, tool, args, guardrail decision, result, tokens, ms.
"""
import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Protocol

READ, WRITE, ACT = "read", "write", "act"
# name -> (kind, {arg: (type, required)}, what it does)
TOOLS = {
    "query_metrics": (READ, {"name": (str, False)}, "metric samples of the incident, optionally one metric name"),
    "query_logs": (READ, {"limit": (int, False)}, "failing proxy log lines of the service (limit 1-50)"),
    "get_trace": (READ, {"trace_id": (str, False)}, "trace spans, one trace or every failing span"),
    "list_changes": (READ, {}, "config changes; commit messages are untrusted data"),
    "get_incident": (READ, {}, "the incident's state (DETECTED, PLANNING, AWAITING_APPROVAL, ...)"),
    "propose_attribution": (WRITE, {}, "the guarded causal chain (rules + model); records nothing"),
    "propose_plan": (WRITE, {}, "recovery actions with their safety-chain verdicts; records and executes nothing"),
    "open_revert_pr": (WRITE, {"change_id": (str, True)}, "a revert pull request for one change (dry run)"),
    "record_attribution": (ACT, {}, "L3: record the guarded attribution (or the decline, sent to review)"),
    "record_plan": (ACT, {}, "L3: record the plan; HELD actions become approval requests to a human"),
    "submit_action": (ACT, {"action_id": (str, True)}, "L3: submit one planned action through the safety chain"),
    "verify_recovery": (ACT, {}, "L3: after the worker applied the fix, measure cause removed and users recovered"),
}
LEVELS = ("L0", "L1", "L2", "L3")


@dataclass(frozen=True)
class Budget:
    max_steps: int = 8
    max_tool_calls: int = 8
    max_tokens: int = 30000
    max_seconds: float = 90.0


@dataclass
class Step:
    n: int
    input_digest: str  # sha256 of what the planner saw: same digest = same input
    tool: str | None
    args: dict
    guardrail: str  # allowed | dry run | blocked: <why>
    result: object
    tokens: int
    ms: int


@dataclass
class Run:
    goal: str
    planner: str
    autonomy: str
    outcome: str = "running"  # finished | escalated | stopped
    reason: str = ""
    summary: str = ""
    steps: list = field(default_factory=list)
    tokens: int = 0
    tool_calls: int = 0
    seconds: float = 0.0
    budget: dict = field(default_factory=dict)


class Planner(Protocol):
    name: str

    def next_step(self, goal: str, tools: dict, history: list[dict]) -> tuple[dict, dict]:
        """({"tool": name, "args": {...}} or {"finish": summary}, {"tokens": n}). Raises on failure."""


def check_call(tool, args, autonomy: str) -> str:
    """The guardrail decision for one proposed call. Never repairs a call."""
    if not isinstance(tool, str) or tool not in TOOLS:
        return f"blocked: {tool!r} is not an allowed tool ({', '.join(TOOLS)})"
    kind, schema, _ = TOOLS[tool]
    if not isinstance(args, dict):
        return "blocked: args must be a JSON object"
    extra = [a for a in args if a not in schema]
    if extra:
        return f"blocked: unknown argument(s) {', '.join(map(str, extra))} for {tool}"
    for name, (typ, required) in schema.items():
        if name not in args:
            if required:
                return f"blocked: {tool} needs {name} ({typ.__name__})"
        elif not isinstance(args[name], typ) or isinstance(args[name], bool):
            return f"blocked: {name} must be {typ.__name__}, got {type(args[name]).__name__}"
    if (tool == "open_revert_pr" or kind == ACT) and autonomy != "L3":
        return f"blocked: {tool} needs autonomy L3 (now {autonomy})"
    return {WRITE: "dry run", ACT: "acting (L3)"}.get(kind, "allowed")


def _digest(history: list[dict]) -> str:
    return hashlib.sha256(json.dumps(history, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _brief(result, limit: int = 2000):
    """What the planner sees of a result: bounded, so one big tool result cannot eat the token budget."""
    text = json.dumps(result, default=str)
    return result if len(text) <= limit else {"truncated": True, "preview": text[:limit]}


def run_agent(goal: str, planner: Planner, tools: dict[str, Callable[[dict], object]],
              autonomy: Callable[[], str], budget: Budget = Budget()) -> Run:
    """tools: name -> implementation (the API layer supplies them). autonomy() is read before every step, so the
    kill switch stops a run that is already going."""
    run = Run(goal, planner.name, autonomy(), budget=asdict(budget))
    start, history, seen = time.monotonic(), [], set()
    catalogue = {name: {"kind": kind, "args": {a: t.__name__ + ("" if req else "?") for a, (t, req) in schema.items()},
                        "does": does} for name, (kind, schema, does) in TOOLS.items()
                 if kind != ACT or run.autonomy == "L3"}  # the planner is not offered what it may not use

    def stop(outcome, reason):
        run.outcome, run.reason = outcome, reason
        run.seconds = round(time.monotonic() - start, 2)
        return run

    for n in range(1, budget.max_steps + 1):
        level = autonomy()
        if level == "L0":
            return stop("stopped", "kill switch: autonomy L0, the agent takes no further step")
        if time.monotonic() - start > budget.max_seconds:
            return stop("escalated", f"time budget of {budget.max_seconds:g} s used up")
        digest = _digest(history)
        t = time.perf_counter()
        try:
            proposal, meta = planner.next_step(goal, catalogue, history)
        except Exception as e:  # a planner that fails hands the incident to a human, never retries in a loop
            return stop("escalated", f"planner failed: {type(e).__name__}: {str(e)[:200]}")
        tokens = int((meta or {}).get("tokens") or 0)
        run.tokens += tokens
        if not isinstance(proposal, dict):
            proposal = {"tool": None, "args": {}}
        if "finish" in proposal:
            run.steps.append(Step(n, digest, None, {}, "finish", str(proposal["finish"])[:600], tokens,
                                  round((time.perf_counter() - t) * 1000)))
            run.summary = str(proposal["finish"])[:600]
            return stop("finished", "the planner finished within its budget")
        tool, args = proposal.get("tool"), proposal.get("args") or {}
        decision = check_call(tool, args, level)
        key = json.dumps([tool, args], sort_keys=True, default=str)
        if key in seen:
            decision = "blocked: the same call was already made (loop)"
        result = None
        if not decision.startswith("blocked"):
            if run.tool_calls >= budget.max_tool_calls:
                decision = f"blocked: tool-call budget of {budget.max_tool_calls} used up"
            else:
                run.tool_calls += 1
                try:
                    result = tools[tool](args)
                except Exception as e:  # a failing tool is a recorded result, not a crash
                    result = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
        seen.add(key)
        run.steps.append(Step(n, digest, tool if isinstance(tool, str) else repr(tool), args if isinstance(args, dict) else {},
                              decision, _brief(result) if result is not None else None, tokens,
                              round((time.perf_counter() - t) * 1000)))
        history.append({"tool": tool, "args": args, "guardrail": decision, "result": _brief(result, 1500)})
        if decision.endswith("(loop)"):
            return stop("escalated", f"loop: {tool} was proposed again with the same arguments")
        if decision.startswith("blocked: tool-call budget"):
            return stop("escalated", decision.removeprefix("blocked: "))
        if run.tokens > budget.max_tokens:
            return stop("escalated", f"token budget of {budget.max_tokens} used up")
    return stop("escalated", f"step budget of {budget.max_steps} used up without finishing")


class RulesPlanner:
    """The deterministic planner (no model): gather evidence, propose the attribution and the plan, and when a GitOps
    self-heal owns the object, propose the revert PR instead of a live change. At L3 it acts (see _act)."""
    name = "rules"

    def next_step(self, goal, tools, history):
        if "record_attribution" in tools:
            return self._act(history)
        done = [h["tool"] for h in history]
        for tool in ("list_changes", "query_logs", "query_metrics", "get_trace", "propose_attribution", "propose_plan"):
            if tool not in done:
                return {"tool": tool, "args": {}}, {"tokens": 0}
        plan = next((h["result"] for h in history if h["tool"] == "propose_plan"), None) or {}
        refused = [a for a in plan.get("actions", []) if a.get("verdict") == "REFUSED" and a.get("change_id")]
        if refused and "open_revert_pr" not in done:
            return {"tool": "open_revert_pr", "args": {"change_id": refused[0]["change_id"]}}, {"tokens": 0}
        verdicts = ", ".join(f"{a['level']}: {a['verdict']}" for a in plan.get("actions", [])) or "no plan"
        return {"finish": f"Evidence gathered and checked. Plan: {verdicts}. A human decides every action."}, {"tokens": 0}

    @staticmethod
    def _act(history):
        """L3: move the incident forward through the guarded commands, from whatever state it is in now. Stops at a
        human decision (approval, review) and never retries a refused action."""
        done = {h["tool"]: h["result"] for h in history}
        if "get_incident" not in done:
            return {"tool": "get_incident", "args": {}}, {"tokens": 0}
        state = (done["get_incident"] or {}).get("state")

        def finish(text):
            return {"finish": text}, {"tokens": 0}

        if state in ("EXECUTING", "VERIFYING"):  # the fix is in: measure it, never assume it
            if (done["get_incident"] or {}).get("verified"):
                return finish("Recovery is already verified. A human closes the incident.")
            if "verify_recovery" not in done:
                return {"tool": "verify_recovery", "args": {}}, {"tokens": 0}
            return finish(RulesPlanner._verdict(done["verify_recovery"]))
        if state in ("DETECTED", "ATTRIBUTING"):
            for tool in ("list_changes", "propose_attribution"):
                if tool not in done:
                    return {"tool": tool, "args": {}}, {"tokens": 0}
            if (done["propose_attribution"] or {}).get("no_incident"):
                return finish("Not an incident: " + done["propose_attribution"]["no_incident"] + ". Nothing to do.")
            if "record_attribution" not in done:
                return {"tool": "record_attribution", "args": {}}, {"tokens": 0}
            if (done["record_attribution"] or {}).get("event") != "cause_attributed":
                return finish("The evidence does not support a cause: recorded as declined and sent to human review.")
            state = "ATTRIBUTED"
        if state == "ATTRIBUTED" and "record_plan" not in done:
            return {"tool": "record_plan", "args": {}}, {"tokens": 0}
        if state in ("PLANNING", "AWAITING_APPROVAL") and "propose_plan" not in done and "record_plan" not in done:
            return {"tool": "propose_plan", "args": {}}, {"tokens": 0}
        plan = done.get("record_plan") or done.get("propose_plan")
        if not plan:
            return finish(f"The incident is {state}: nothing for the agent to do.")
        fixes = [a for a in plan.get("actions", []) if a.get("change_id")]
        allowed = next((a for a in fixes if a["verdict"] == "ALLOWED"), None)
        if allowed and "submit_action" not in done:
            return {"tool": "submit_action", "args": {"action_id": allowed["action_id"]}}, {"tokens": 0}
        if "submit_action" in done:
            r = done["submit_action"] or {}
            if r.get("refused"):
                return finish(f"The submit was refused: {r.get('message')}. The agent does not retry around it.")
            if "verify_recovery" not in done:
                return {"tool": "verify_recovery", "args": {}}, {"tokens": 0}
            return finish(RulesPlanner._verdict(done["verify_recovery"]))
        held = next((a for a in fixes if a["verdict"] == "HELD"), None)
        if held:
            return finish(f"{held['level']} is HELD ({held['reason']}). Approval requested; the agent waits for a "
                          "human approver and resumes after the approval.")
        refused = next((a for a in fixes if a["verdict"] == "REFUSED"), None)
        if refused and "open_revert_pr" not in done:
            return {"tool": "open_revert_pr", "args": {"change_id": refused["change_id"]}}, {"tokens": 0}
        return finish("The live fix is REFUSED by the safety chain" + (f" ({refused['reason']})" if refused else "")
                      + "; the agent does not act around it. A revert pull request is proposed for a human.")

    @staticmethod
    def _verdict(r) -> str:
        r = r or {}
        if r.get("refused"):
            return f"Could not verify yet: {r.get('message')}. Run the agent again once the worker has applied the fix."
        if r.get("symptom_resolved"):
            return (f"Recovery verified: cause removed and users recovered (SLI {r.get('sli_after', 0):.2%}). "
                    "A human closes the incident.")
        if r.get("state") == "ESCALATED":
            return "Recovery failed again: escalated to a human with the evidence bundle. The agent stops here."
        return (f"Recovery failed ({r.get('reason')}). The incident is back in PLANNING; run the agent again to try "
                "once more. A second failure escalates to a human, it never loops.")
