"""Feature 3, second half: lifecycle state machine, idempotent actions + outbox + worker (R5), verify and close (R6)."""
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.adapters.remediation.sim_cluster import SimCluster
from app.adapters.store.sqlite import SqliteStore
from app.api.main import create_app
from app.core.lifecycle import InvalidTransition, fold, require, verify
from app.worker.runner import drain
from tools.make_fixtures import main as make_fixtures
from tools.replay import seed

HERE = Path(__file__).parent


@pytest.fixture(scope="module")
def fixtures_dir(tmp_path_factory):
    return make_fixtures(tmp_path_factory.mktemp("fxl"))


@pytest.fixture
def env(tmp_path, fixtures_dir):
    db, slo, safety = tmp_path / "ops.db", tmp_path / "slo.yaml", tmp_path / "safety.yaml"
    slo.write_text((HERE / "slo.test.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    safety.write_text((HERE / "safety.test.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    seed(str(fixtures_dir), str(db))
    store = SqliteStore(db)  # the worker's own connection, as in a separate process
    return TestClient(create_app(str(db), str(slo), str(safety))), store, safety


def ev(kind, **note):
    return {"event_type": kind, "note": note}


def state(c, sid):
    return c.get(f"/scenarios/{sid}/incident").json()["state"]


def plan_actions(c, sid):
    """Attribute, then plan: the spec's lifecycle allows a plan only from ATTRIBUTED."""
    c.post(f"/scenarios/{sid}/attributions", json={"actor": "sre-demo"})
    c.post(f"/scenarios/{sid}/plans", json={"actor": "sre-demo"})
    return [d["action"]["id"] for d in c.get(f"/scenarios/{sid}/plan").json()["decisions"]]


def approved_rollback(c, sid):
    """A's change is a human's, 20 min old: the rollback is HELD until an approver releases it."""
    rollback = plan_actions(c, sid)[0]
    c.post(f"/scenarios/{sid}/approvals", json={"actor": "platform-demo", "action_id": rollback})
    return rollback


def submit(c, sid, action, key, actor="sre-demo"):
    return c.post(f"/scenarios/{sid}/actions", json={"actor": actor, "action_id": action, "idempotency_key": key})


def kinds(c, sid):
    return [e["event_type"] for e in c.get(f"/history/scenario-{sid}").json()]


# --- unit: pure core ----------------------------------------------------------------------------------------

def test_state_is_folded_from_events_and_counts_failures():
    events = [ev("cause_attributed"), ev("plan_proposed"), ev("action_submitted"), ev("action_executed", action={}),
              ev("recovery_failed")]
    inc = fold(events)
    assert (inc.state, inc.failed_attempts) == ("PLANNING", 1)
    inc = fold(events + [ev("incident_escalated"), ev("incident_resumed")])
    assert (inc.state, inc.failed_attempts) == ("PLANNING", 0)


def test_reopen_keeps_the_closure():
    inc = fold([ev("action_executed", action={}), ev("recovery_verified"), {"seq": 7, **ev("incident_closed")},
                ev("incident_reopened", reason="came back")])
    assert inc.state == "ATTRIBUTING" and [c["seq"] for c in inc.closures] == [7]


def test_invalid_transition_names_both_states():
    with pytest.raises(InvalidTransition) as e:
        require("DETECTED", "RESOLVED")
    assert (e.value.current, e.value.target) == ("DETECTED", "RESOLVED")
    require("VERIFYING", "RESOLVED")
    require("PLANNING", "PLANNING")  # re-recording is not a move


@pytest.mark.parametrize("current,target", [("DETECTED", "PLANNING"), ("NEEDS_REVIEW", "PLANNING"),
                                            ("ATTRIBUTED", "ATTRIBUTING"), ("AWAITING_APPROVAL", "PLANNING")])
def test_no_shortcuts_outside_the_statement_lifecycle(current, target):
    with pytest.raises(InvalidTransition):
        require(current, target)


def test_verify_judges_cause_and_symptom_separately():
    a = {"kind": "DestinationRule", "value": "200"}
    landed_still_down = verify(a, "200", 1000, 1000, 0.999)
    assert landed_still_down["cause_removed"] and not landed_still_down["symptom_resolved"]
    assert verify(a, "20", 1000, 0, 0.999)["cause_removed"] is False
    assert verify(a, "200", 1000, 1, 0.999)["symptom_resolved"]


# --- R5: idempotent execution through the outbox ---------------------------------------------------------------

def test_full_chain_a_to_resolved_with_budget(env):
    c, store, _ = env
    rollback = approved_rollback(c, "A")
    assert rollback.startswith("rollback:")
    r = submit(c, "A", rollback, "k-a1")
    assert r.status_code == 202 and r.json()["status"] == "pending" and state(c, "A") == "EXECUTING"
    assert drain(store, SimCluster(store)) == 1 and state(c, "A") == "VERIFYING"

    closed_early = c.post("/scenarios/A/closure", json={"actor": "sre-demo"})
    assert closed_early.status_code == 409 and closed_early.json()["error"] == "NOT_VERIFIED"
    assert "closure_refused" in kinds(c, "A")  # the refusal is recorded

    v = c.post("/scenarios/A/verifications", json={"actor": "sre-demo"}).json()["events"]
    assert [e["event_type"] for e in v] == ["recovery_verified"]
    assert v[0]["note"]["cause_removed"] and v[0]["note"]["symptom_resolved"]

    done = c.post("/scenarios/A/closure", json={"actor": "sre-demo", "reason": "pool restored"})
    assert done.status_code == 201 and state(c, "A") == "RESOLVED"
    assert done.json()["event"]["note"]["budget_consumed"] > 0

    assert c.post("/scenarios/A/reopen", json={"actor": "sre-demo"}).status_code == 422  # reason required
    reopened = c.post("/scenarios/A/reopen", json={"actor": "sre-demo", "reason": "errors came back"}).json()
    assert reopened["event"]["note"]["previous_closure"] == done.json()["event"]["seq"]
    assert state(c, "A") == "ATTRIBUTING" and "incident_closed" in kinds(c, "A")  # history kept


def test_same_key_twice_is_a_recorded_replay_with_no_second_effect(env):
    c, store, _ = env
    rollback = approved_rollback(c, "A")
    submit(c, "A", rollback, "k-r")
    drain(store, SimCluster(store))
    again = submit(c, "A", rollback, "k-r")
    assert again.status_code == 200 and again.json()["replayed"]
    assert again.json()["outcome"]["event_type"] == "action_executed"  # the original outcome
    assert drain(store, SimCluster(store)) == 0
    assert kinds(c, "A").count("action_executed") == 1 and kinds(c, "A").count("action_replayed") == 1


def test_replay_is_answered_even_after_the_incident_moved_on(env):
    """Idempotency is checked before state: a retry after RESOLVED is 200, not 409."""
    c, store, _ = env
    rollback = approved_rollback(c, "A")
    submit(c, "A", rollback, "k-late")
    drain(store, SimCluster(store))
    c.post("/scenarios/A/verifications", json={"actor": "sre-demo"})
    c.post("/scenarios/A/closure", json={"actor": "sre-demo"})
    assert state(c, "A") == "RESOLVED"
    assert submit(c, "A", rollback, "k-late").status_code == 200
    fresh = submit(c, "A", rollback, "k-new")
    assert fresh.status_code == 409 and fresh.json()["error"] == "INVALID_TRANSITION"


def test_validation_order_and_errors(env):
    c, _, _ = env
    assert c.post("/scenarios/A/actions", json={"actor": "sre-demo", "action_id": "x"}).status_code == 422
    assert submit(c, "ZZ", "x", "k").status_code == 404
    assert submit(c, "A", "rollback:nope", "k").status_code == 404  # never mapped to the nearest action
    rollback = c.get("/scenarios/A/plan").json()["decisions"][0]["action"]["id"]
    c.post("/scenarios/A/approvals", json={"actor": "platform-demo", "action_id": rollback})
    before_plan = submit(c, "A", rollback, "k-state")
    assert before_plan.status_code == 409 and before_plan.json()["error"] == "INVALID_TRANSITION"
    escalate = plan_actions(c, "A")[1]
    submit(c, "A", rollback, "k-1")
    reused = submit(c, "A", escalate, "k-1")
    assert reused.status_code == 409 and reused.json()["error"] == "IDEMPOTENCY_KEY_REUSED"
    assert submit(c, "B", "anything", "k-b").status_code == 404  # B is not burning: no actions exist


def test_unapproved_recent_human_change_is_refused_then_runs_after_approval(env):
    c, store, _ = env
    rollback = plan_actions(c, "F")[0]
    r = submit(c, "F", rollback, "k-f", actor="auto-agent")
    body = r.json()
    assert r.status_code == 409 and body["error"] == "APPROVAL_MISSING"
    assert "platform-demo" in body["detail"] and "farhana.akter" in body["detail"]  # approver role + the human
    assert state(c, "F") == "AWAITING_APPROVAL" and "action_rejected" in kinds(c, "F")
    c.post("/scenarios/F/approvals", json={"actor": "platform-demo", "action_id": rollback})
    assert submit(c, "F", rollback, "k-f").status_code == 202  # a rejected key was never stored
    assert drain(store, SimCluster(store)) == 1


def test_self_heal_refusal_names_its_guard_and_escalation_hands_over(env):
    c, store, _ = env
    rollback, escalate = plan_actions(c, "G")
    r = submit(c, "G", rollback, "k-g")
    assert r.status_code == 409 and r.json()["error"] == "SELF_HEAL_OWNER"
    assert submit(c, "G", escalate, "k-g-esc").status_code == 202
    drain(store, SimCluster(store))
    assert state(c, "G") == "ESCALATED"
    assert c.post("/scenarios/G/resume", json={"actor": "sre-demo", "reason": "I own it"}).status_code == 201
    assert state(c, "G") == "PLANNING"
    assert c.post("/scenarios/G/resume", json={"actor": "sre-demo"}).status_code == 409


def test_failed_remediation_escalates_instead_of_looping(env):
    c, store, _ = env
    rollback = plan_actions(c, "H")[0]
    assert submit(c, "H", rollback, "k-h1").status_code == 202  # old change, every guard passes
    drain(store, SimCluster(store))
    first = c.post("/scenarios/H/verifications", json={"actor": "sre-demo"}).json()["events"]
    assert [e["event_type"] for e in first] == ["recovery_failed"]
    assert first[0]["note"]["cause_removed"] and not first[0]["note"]["symptom_resolved"]
    assert state(c, "H") == "PLANNING"

    submit(c, "H", rollback, "k-h2")
    drain(store, SimCluster(store))
    second = c.post("/scenarios/H/verifications", json={"actor": "sre-demo"}).json()["events"]
    assert [e["event_type"] for e in second] == ["recovery_failed", "incident_escalated"]
    bundle = second[1]["note"]["bundle"]
    assert bundle["evidence"] and len(bundle["verifications"]) == 2
    assert state(c, "H") == "ESCALATED"
    assert submit(c, "H", rollback, "k-h3").json()["error"] == "INVALID_TRANSITION"  # no third try
    assert c.post("/scenarios/H/closure", json={"actor": "sre-demo"}).status_code == 409
    assert c.get("/health").status_code == 200 and c.get("/history/scenario-H").status_code == 200


def test_kill_switch_refuses_every_action(env):
    c, _, safety = env
    safety.write_text(safety.read_text(encoding="utf-8").replace("autonomy_level: L2", "autonomy_level: L0"),
                      encoding="utf-8")
    rollback = plan_actions(c, "A")[0]
    r = submit(c, "A", rollback, "k-kill")
    assert r.status_code == 409 and r.json()["error"] == "AUTONOMY_LEVEL"


def test_action_outbox_and_event_are_one_transaction(env):
    _, store, _ = env
    action = {"id": "x", "kind": None}
    store.submit_action("scenario-A", "A", "dup", action, "sre-demo")
    count = len(store.events("scenario-A"))
    with pytest.raises(sqlite3.IntegrityError):
        store.submit_action("scenario-A", "A", "dup", action, "sre-demo")
    assert len(store.events("scenario-A")) == count  # the event was rolled back with the failed insert
    assert len(store.pending_outbox()) == 1


def test_outcome_is_recorded_once_even_if_two_workers_race(env):
    _, store, _ = env
    store.submit_action("scenario-A", "A", "race", {"id": "x", "kind": None, "title": "page"}, "sre-demo")
    seq = store.pending_outbox()[0]["seq"]
    first = store.complete_outbox(seq, [("scenario-A", "action_executed", "worker", {})])
    second = store.complete_outbox(seq, [("scenario-A", "action_executed", "worker", {})])
    assert (first, second) == (True, False)


def test_plan_needs_an_attribution_and_a_declined_cause_needs_review(env):
    c, _, _ = env
    assert c.post("/scenarios/A/plans", json={"actor": "sre-demo"}).json()["error"] == "INVALID_TRANSITION"
    c.post("/scenarios/P/attributions", json={"actor": "sre-demo"})  # insufficient evidence
    assert state(c, "P") == "NEEDS_REVIEW"
    assert c.post("/scenarios/P/plans", json={"actor": "sre-demo"}).json()["error"] == "INVALID_TRANSITION"
    c.post("/scenarios/A/attributions", json={"actor": "sre-demo"})
    again = c.post("/scenarios/A/attributions", json={"actor": "sre-demo"})
    assert again.status_code == 409 and "ATTRIBUTED" in again.json()["message"]


def test_rejected_plan_goes_to_review_then_back_through_attribution(env):
    c, _, _ = env
    rollback = plan_actions(c, "F")[0]
    assert state(c, "F") == "AWAITING_APPROVAL"
    body = {"actor": "platform-demo", "action_id": rollback, "reason": "keep the emergency cap"}
    assert c.post("/scenarios/F/rejections", json={**body, "actor": "sre-demo"}).status_code == 403
    assert c.post("/scenarios/F/rejections", json={**body, "action_id": "nope"}).status_code == 404
    assert c.post("/scenarios/F/rejections", json=body).status_code == 201
    assert state(c, "F") == "NEEDS_REVIEW"
    assert c.post("/scenarios/F/rejections", json=body).status_code == 409  # not awaiting approval any more
    c.post("/scenarios/F/attributions", json={"actor": "sre-demo"})  # reviewer input
    assert state(c, "F") == "ATTRIBUTED"


def test_reopen_only_from_resolved(env):
    c, _, _ = env
    r = c.post("/scenarios/A/reopen", json={"actor": "sre-demo", "reason": "x"})
    assert r.status_code == 409 and r.json()["error"] == "INVALID_TRANSITION"


def test_age_comes_from_the_clock_port(env, monkeypatch, tmp_path):
    """CLOCK=system: a 20-min-old change measured against today's wall clock is old, so A is no longer held for it."""
    c, _, _ = env
    held = c.get("/scenarios/A/plan").json()["decisions"][0]
    assert held["verdict"] == "HELD"
    monkeypatch.setenv("CLOCK", "system")
    db = tmp_path / "ops.db"
    live = TestClient(create_app(str(db), str(HERE / "slo.test.yaml"), str(HERE / "safety.test.yaml")))
    d = live.get("/scenarios/A/plan").json()["decisions"][0]
    assert {g["guard"]: g["status"] for g in d["guards"]}["recent human change"] == "pass"
