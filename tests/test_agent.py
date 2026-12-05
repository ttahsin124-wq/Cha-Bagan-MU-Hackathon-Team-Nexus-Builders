"""Feature 11: the bounded agent (R15, R16). Allowlisted typed tools, dry-run writes, budgets, loop detection, kill
switch, autonomy levels and a recorded trajectory. No network: the model planner runs against httpx.MockTransport."""
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.reasoning.fault import FaultReasoner
from app.adapters.reasoning.llm import NimReasoner
from app.api.main import create_app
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
    return lambda reasoner=None: TestClient(create_app(str(db), str(slo), str(safety), reasoner=reasoner))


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
