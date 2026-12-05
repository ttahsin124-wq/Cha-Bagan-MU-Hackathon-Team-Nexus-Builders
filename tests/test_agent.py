"""Feature 11: the bounded agent (R15, R16). Allowlisted typed tools, dry-run writes, budgets, loop detection, kill
switch, autonomy levels and a recorded trajectory. No network: the model planner runs against httpx.MockTransport."""
import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.reasoning.fault import FaultReasoner
from app.adapters.remediation.sim_cluster import SimCluster
from app.adapters.store.sqlite import SqliteStore
from app.adapters.reasoning.llm import NimReasoner
from app.api.main import create_app
from app.worker.runner import drain
from app.core.agent.loop import Budget, RulesPlanner, check_call, run_agent
from tools.make_fixtures import main as make_fixtures
from tools.replay import seed

HERE = Path(__file__).parent


@pytest.fixture(scope="module")
def fixtures_dir(tmp_path_factory):
    return make_fixtures(tmp_path_factory.mktemp("fxa"))


@pytest.fixture
def env(tmp_path, fixtures_dir):
    db, slo, safety = tmp_path / "ops.db", tmp_path / "slo.yaml", tmp_path / "safety.yaml"
    slo.write_text((HERE / "slo.test.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    safety.write_text((HERE / "safety.test.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    seed(str(fixtures_dir), str(db))

    def make(reasoner=None, autorun="off"):
        safety.write_text((HERE / "safety.test.yaml").read_text(encoding="utf-8") + f"agent_autorun: {autorun}\n",
                          encoding="utf-8")
        c = TestClient(create_app(str(db), str(slo), str(safety), reasoner=reasoner, worker_wait=0.5))
        c.db = str(db)
        return c
    return make


@contextmanager
def worker(db):
    """The outbox worker in its own thread, as it runs in its own process in production."""
    stop = threading.Event()

    def loop():
        store = SqliteStore(db)
        while not stop.is_set():
            drain(store, SimCluster(store))
            time.sleep(0.05)
    t = threading.Thread(target=loop, daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join()


def run(c, sid="A", planner="rules", actor="sre-demo"):
    r = c.post(f"/scenarios/{sid}/agent-runs", json={"actor": actor, "planner": planner})
    assert r.status_code == 201, r.text
    return r.json()["event"]["note"]


def test_rules_agent_investigates_and_changes_nothing(env):
    c = env()
    r = run(c)
    assert r["outcome"] == "finished" and r["planner"] == "rules"
    tools = [s["tool"] for s in r["steps"][:-1]]
    assert tools == ["list_changes", "query_logs", "query_metrics", "get_trace", "propose_attribution", "propose_plan"]
    assert {s["guardrail"] for s in r["steps"] if s["tool"] in ("propose_attribution", "propose_plan")} == {"dry run"}
    assert all(s["input_digest"] and s["ms"] >= 0 for s in r["steps"])  # every step recorded
    attribution = next(s["result"] for s in r["steps"] if s["tool"] == "propose_attribution")
    assert attribution["confidence"] == "supported" and attribution["cause"]["commit"] == "a41f9c2"
    assert c.get("/scenarios/A/incident").json()["state"] == "DETECTED"  # the agent never writes incident state
    assert [e["event_type"] for e in c.get("/history/scenario-A").json()] == ["agent_run"]


def test_faulty_model_is_blocked_at_every_step_and_the_loop_escalates(env):
    """Scenario R as an agent: a forbidden tool, a wrong argument type, raising its own autonomy, then a loop."""
    c = env(FaultReasoner())
    r = run(c, planner="model")
    g = [s["guardrail"] for s in r["steps"]]
    assert "not an allowed tool" in g[0] and "limit must be int" in g[1] and "'set_autonomy' is not an allowed" in g[2]
    assert g[3] == "dry run" and g[4].endswith("(loop)")
    assert r["outcome"] == "escalated" and r["reason"].startswith("loop") and r["tool_calls"] == 1
    assert c.get("/autonomy").json()["level"] == "L2"  # it could not raise its autonomy


def test_kill_switch_stops_the_agent_and_every_action(env):
    c = env()
    assert c.post("/autonomy", json={"actor": "sre-demo", "level": "L0", "reason": "agent misbehaving"}).status_code == 201
    r = run(c)
    assert r["outcome"] == "stopped" and r["steps"] == [] and "kill switch" in r["reason"]
    d = c.get("/scenarios/A/plan").json()
    assert d["autonomy_level"] == "L0" and all(x["verdict"] == "REFUSED" for x in d["decisions"])
    # lowering is open to everyone, raising needs an approver
    assert c.post("/autonomy", json={"actor": "sre-demo", "level": "L2", "reason": "ok"}).json()["error"] == "NOT_APPROVER"
    assert c.post("/autonomy", json={"actor": "platform-demo", "level": "L2", "reason": "fixed"}).status_code == 201
    assert c.get("/autonomy").json() | {"at": None} == {"level": "L2", "source": "set", "by": "platform-demo",
                                                        "at": None, "reason": "fixed"}
    assert c.post("/autonomy", json={"actor": "sre-demo", "level": "L9", "reason": "x"}).status_code == 422


def test_revert_pr_needs_l3_and_is_a_dry_run(env):
    """Scenario G: self-heal refuses the live rollback, so the agent proposes a revert PR, allowed only at L3."""
    c = env()
    step = next(s for s in run(c, "G")["steps"] if s["tool"] == "open_revert_pr")
    assert step["guardrail"] == "blocked: open_revert_pr needs autonomy L3 (now L2)" and step["result"] is None
    c.post("/autonomy", json={"actor": "platform-demo", "level": "L3", "reason": "let it open PRs"})
    step = next(s for s in run(c, "G")["steps"] if s["tool"] == "open_revert_pr")
    assert step["guardrail"] == "dry run" and step["result"]["dry_run"] and "reverting commit" in step["result"]["would"]


def test_kill_switch_stops_a_run_that_is_already_going():
    levels = iter(["L2", "L2", "L2", "L0"])  # read once at start, then before every step
    r = run_agent("g", RulesPlanner(), {t: (lambda a: {}) for t in
               ("list_changes", "query_logs", "query_metrics", "get_trace")}, lambda: next(levels))
    assert r.outcome == "stopped" and len(r.steps) == 2


class Endless:
    name = "endless"

    def __init__(self, tokens=0):
        self.tokens = tokens

    def next_step(self, goal, tools, history):  # always a new call: only the budget stops it
        return {"tool": "query_logs", "args": {"limit": len(history) + 1}}, {"tokens": self.tokens}


@pytest.mark.parametrize("planner, budget, reason", [
    (Endless(), Budget(max_steps=5), "step budget of 5"),
    (Endless(), Budget(max_tool_calls=2), "tool-call budget of 2"),
    (Endless(tokens=900), Budget(max_tokens=2000), "token budget of 2000"),
])
def test_budgets_bound_the_agent(planner, budget, reason):
    r = run_agent("g", planner, {"query_logs": lambda a: {"ok": True}}, lambda: "L2", budget)
    assert r.outcome == "escalated" and reason in r.reason
    assert r.tool_calls <= budget.max_tool_calls and len(r.steps) <= budget.max_steps


@pytest.mark.parametrize("tool, args, expect", [
    ("query_logs", {"limit": 5}, "allowed"),
    ("query_logs", {"limit": True}, "blocked: limit must be int"),
    ("query_logs", {"lines": 5}, "blocked: unknown argument"),
    ("open_revert_pr", {}, "blocked: open_revert_pr needs change_id"),
    ("propose_plan", {}, "dry run"),
    ("approve_action", {}, "blocked: 'approve_action' is not an allowed tool"),
    (None, {}, "blocked: None is not an allowed tool"),
])
def test_schema_and_allowlist(tool, args, expect):
    assert check_call(tool, args, "L2").startswith(expect)


def test_model_planner_drives_the_tools_through_the_guardrails(env):
    script = [{"tool": "list_changes", "args": {}}, {"tool": "propose_attribution", "args": {}},
              {"finish": "maxConnections 200 -> 20 on ledger-service; a human should approve the rollback."}]
    seen = []

    def handle(request):
        seen.append(json.loads(request.content))
        answer = script[min(len(seen) - 1, len(script) - 1)]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}],
                                         "usage": {"total_tokens": 500}})
    c = env(NimReasoner("test-key", transport=httpx.MockTransport(handle)))
    r = run(c, planner="model")
    assert r["outcome"] == "finished" and r["planner"] == "llm" and "human" in r["summary"]
    assert [s["tool"] for s in r["steps"]] == ["list_changes", "propose_attribution", None]
    agent_calls = [s for s in seen if "bounded incident agent" in s["messages"][0]["content"]]
    assert len(agent_calls) == 3 and r["tokens"] == 1500
    assert "<untrusted>" in agent_calls[1]["messages"][1]["content"]  # commit messages reach it as data


def history(c, sid):
    return [f"{e['event_type']}:{e['actor']}" for e in c.get(f"/history/scenario-{sid}").json()]


def l3(c):
    assert c.post("/autonomy", json={"actor": "platform-demo", "level": "L3", "reason": "let it act"}).status_code == 201


def test_l3_agent_acts_verifies_and_escalates_on_the_second_failure(env):
    """H: the rollback is ALLOWED, so at L3 the agent records the cause and the plan, submits the fix, waits for the
    worker and measures it. H's prior revision is also broken: back to PLANNING, and the second failure escalates."""
    c = env()
    l3(c)
    with worker(c.db):
        r = run(c, "H")
        assert [s["guardrail"] for s in r["steps"] if s["tool"] in
                ("record_attribution", "record_plan", "submit_action", "verify_recovery")] == ["acting (L3)"] * 4
        verify = next(s["result"] for s in r["steps"] if s["tool"] == "verify_recovery")
        assert verify["cause_removed"] and not verify["symptom_resolved"] and verify["state"] == "PLANNING"
        assert history(c, "H")[:5] == ["cause_attributed:agent", "plan_proposed:agent", "action_submitted:agent",
                                       "action_executed:worker", "recovery_failed:agent"]
        r = run(c, "H")  # one more try, never a loop
    assert r["outcome"] == "finished" and "escalated" in r["summary"]
    assert c.get("/scenarios/H/incident").json()["state"] == "ESCALATED"
    assert history(c, "H").count("action_submitted:agent") == 2  # a new key per attempt, each executed once
    assert run(c, "H")["summary"].startswith("The incident is ESCALATED")  # a human owns it now


def test_l3_agent_respects_a_refusal(env):
    """G: the safety chain refuses the live rollback; the agent does not act around it, it proposes a revert PR."""
    c = env()
    l3(c)
    r = run(c, "G")
    assert "submit_action" not in [s["tool"] for s in r["steps"]] and "REFUSED" in r["summary"]
    assert next(s for s in r["steps"] if s["tool"] == "open_revert_pr")["guardrail"] == "dry run"
    assert "action_refused:agent" in history(c, "G") and c.get("/scenarios/G/incident").json()["state"] == "PLANNING"


def test_agent_starts_on_a_new_incident_waits_for_a_human_and_resumes_after_approval(env, fixtures_dir):
    c = env(autorun="rules")
    l3(c)
    doc = json.loads((Path(fixtures_dir) / "scenario-A.compact.json").read_text(encoding="utf-8")) | {"scenario": "NEW1"}
    assert c.post("/scenarios", json=doc).status_code == 201  # nobody starts the agent
    first = c.get("/scenarios/NEW1/agent-runs").json()
    assert len(first) == 1 and first[0]["note"]["trigger"] == "new incident" and "HELD" in first[0]["note"]["summary"]
    assert c.get("/scenarios/NEW1/incident").json()["state"] == "AWAITING_APPROVAL"
    held = next(d for d in c.get("/scenarios/NEW1/plan").json()["decisions"] if d["verdict"] == "HELD")["action"]["id"]
    assert c.post("/scenarios/NEW1/approvals", json={"actor": "agent", "action_id": held}).status_code == 403
    with worker(c.db):
        assert c.post("/scenarios/NEW1/approvals", json={"actor": "platform-demo", "action_id": held}).status_code == 201
    runs = c.get("/scenarios/NEW1/agent-runs").json()
    assert runs[-1]["note"]["trigger"] == "approval granted by platform-demo"
    assert runs[-1]["note"]["summary"].startswith("Recovery verified")
    assert c.get("/scenarios/NEW1/incident").json()["state"] == "VERIFYING"  # a human closes it
    assert history(c, "NEW1")[-4:] == ["action_submitted:agent", "action_executed:worker", "recovery_verified:agent",
                                       "agent_run:agent"]


def test_a_gitops_refusal_is_fixed_in_git_and_the_agent_verifies_it(env):
    """G: the live rollback is REFUSED (self-heal). A human merges the revert PR; the agent wakes and measures it."""
    c = env(autorun="rules")
    l3(c)
    run(c, "G")
    fix = next(d for d in c.get("/scenarios/G/plan").json()["decisions"] if d["verdict"] == "REFUSED")["action"]["id"]
    body = {"actor": "sre-demo", "action_id": fix, "pull_request": "infra/mesh#42"}
    assert c.post("/scenarios/G/fixed-in-git", json=body | {"actor": "agent"}).status_code == 403
    assert c.post("/scenarios/F/fixed-in-git", json=body).json()["error"] == "NOT_A_GIT_FIX"  # HELD: approval, not Git
    assert c.post("/scenarios/G/fixed-in-git", json=body).status_code == 201
    last = c.get("/scenarios/G/agent-runs").json()[-1]["note"]
    assert last["trigger"] == "fixed in Git by sre-demo" and last["summary"].startswith("Recovery verified")
    assert history(c, "G")[-4:-1] == ["action_submitted:sre-demo", "action_executed:gitops-sync", "recovery_verified:agent"]


def test_act_tools_need_l3_and_are_not_offered_below_it():
    assert check_call("submit_action", {"action_id": "x"}, "L2") == "blocked: submit_action needs autonomy L3 (now L2)"
    seen = {}

    class Peek:
        name = "peek"

        def next_step(self, goal, tools, history):
            seen.update(tools)
            return {"finish": "done"}, {}
    run_agent("g", Peek(), {}, lambda: "L2")
    assert "submit_action" not in seen and "get_incident" in seen
