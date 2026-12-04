"""Feature 3: recovery-ladder plan and the safety chain (R4, R5): held, refused or allowed, always with the reason."""
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.adapters.config import load_safety
from app.adapters.telemetry.fixture import load_fixture
from app.api.main import create_app
from app.core.attribution.attribute import attribute
from app.core.safety.chain import GUARDS, check, propose_plan
from app.core.model import Controller
from tools.make_fixtures import main as make_fixtures
from tools.replay import seed
from tests.test_feature1 import CONFIG

SAFETY = Path(__file__).resolve().parent / "safety.test.yaml"


@pytest.fixture(scope="module")
def fixtures_dir(tmp_path_factory):
    return make_fixtures(tmp_path_factory.mktemp("fx3"))


@pytest.fixture
def api(tmp_path, fixtures_dir):
    db, slo, safety = tmp_path / "ops.db", tmp_path / "slo.yaml", tmp_path / "safety.yaml"
    slo.write_text(CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
    safety.write_text(SAFETY.read_text(encoding="utf-8"), encoding="utf-8")
    seed(str(fixtures_dir), str(db))
    return TestClient(create_app(str(db), str(slo), str(safety))), safety


def rollback(api, sid):
    return api[0].get(f"/scenarios/{sid}/plan").json()["decisions"][0]


def guards(decision):
    return {g["guard"]: (g["status"], g["reason"]) for g in decision["guards"]}


# --- unit: the chain itself -------------------------------------------------------------------------

@pytest.fixture
def g(fixtures_dir):
    """Scenario G inputs: an old human change, self-heal off unless a test turns it on."""
    fx = load_fixture(fixtures_dir / "scenario-G.compact.json")
    chain = attribute("payments-api", fx.logs, fx.metrics, fx.spans, fx.changes)
    policy = load_safety(SAFETY)
    calm = [replace(c, self_heal=False) for c in fx.controllers]
    return dict(fx=fx, policy=policy, action=propose_plan(chain, policy)[0], calm=calm, now=fx.end)


def run(g, action=None, controllers=None, policy=None, **kw):
    return check(action or g["action"], g["fx"].changes, g["calm"] if controllers is None else controllers,
                 policy or g["policy"], g["now"], **kw)


def test_guards_run_in_the_declared_order(g):
    assert [r.guard for r in run(g).guards] == list(GUARDS) == [
        "recent human change", "emergency pattern", "self-heal owner", "sync window",
        "idempotency class", "blast radius", "autonomy level", "approval"]


def test_old_idempotent_change_with_no_controller_is_allowed(g):
    d = run(g)
    assert d.verdict == "ALLOWED" and all(r.status == "pass" for r in d.guards)


def test_non_idempotent_action_is_held_with_the_reason(g):
    d = run(g, action=replace(g["action"], idempotency="non-idempotent", reversible=False))
    assert d.verdict == "HELD" and "non-idempotent, not reversible" in d.reason


def test_wide_blast_radius_is_held(g):
    d = run(g, action=replace(g["action"], blast_radius=3))
    assert d.verdict == "HELD" and "touches 3 objects" in d.reason


@pytest.mark.parametrize("level, verdict", [("L0", "REFUSED"), ("L1", "HELD"), ("L2", "ALLOWED"), ("L3", "ALLOWED")])
def test_autonomy_level_decides_what_may_run_alone(g, level, verdict):
    assert run(g, policy=replace(g["policy"], autonomy_level=level)).verdict == verdict


def test_open_deny_window_holds(g):
    ctl = [replace(c, deny_windows=(("01:00", "03:00", "payment freeze"),)) for c in g["calm"]]
    d = run(g, controllers=ctl)
    assert d.verdict == "HELD" and "payment freeze" in d.reason


def test_deny_window_over_midnight(g):
    ctl = [replace(c, deny_windows=(("23:00", "02:30", "nightly batch"),)) for c in g["calm"]]
    assert run(g, controllers=ctl).verdict == "HELD"


def test_automation_author_is_not_a_human(g):
    young = [replace(c, timestamp=g["now"] - timedelta(minutes=5), author="mesh-tuner-bot") for c in g["fx"].changes]
    d = check(g["action"], young, g["calm"], g["policy"], g["now"])
    assert d.verdict == "ALLOWED"


def test_change_without_an_author_needs_a_human(g):
    nobody = [replace(c, author=" ") for c in g["fx"].changes]
    d = check(g["action"], nobody, g["calm"], g["policy"], g["now"])
    assert d.verdict == "HELD" and "no identified author" in d.reason


def test_unknown_object_kind_is_never_mapped_to_a_repository(g):
    d = run(g, action=replace(g["action"], kind="MeshThing"))
    assert d.verdict == "HELD" and "no repository is known for MeshThing" in d.reason


def test_refusal_is_not_released_by_an_approval(g):
    d = run(g, controllers=[Controller("gitops-sync", "infra/mesh", True, 30)], approved_by="platform-demo")
    assert d.verdict == "REFUSED"


def test_plan_is_ordered_least_to_most_invasive_and_never_restarts(g):
    levels = [a.level for a in propose_plan(attribute("payments-api", g["fx"].logs, g["fx"].metrics, g["fx"].spans,
                                                      g["fx"].changes), g["policy"])]
    ladder = list(g["policy"].ladder)
    assert levels == sorted(levels, key=ladder.index) and levels[0] != "refresh"
    assert all(a.reversibility for a in propose_plan(attribute("payments-api", [], [], [], []), g["policy"]))


# --- scenarios through the API ----------------------------------------------------------------------

def test_a_rollback_of_a_human_change_minutes_ago_is_held_with_author_and_age(api):
    d = rollback(api, "A")
    assert d["verdict"] == "HELD" and d["action"]["level"] == "roll back"
    status, reason = guards(d)["recent human change"]
    assert status == "hold" and "rafi.ahmed" in reason and "20 min ago" in reason


def test_a_field_level_rollback_ignores_a_later_change_to_another_field(api):
    reason = guards(rollback(api, "A"))["recent human change"][1]
    assert "nadia.karim" not in reason  # her change is to loadBalancer, not maxConnections


def test_f_emergency_change_by_a_human_is_held_and_both_reasons_are_listed(api):
    d = rollback(api, "F")
    gs = guards(d)
    assert d["verdict"] == "HELD"
    assert gs["recent human change"][0] == "hold" and "22 min ago" in gs["recent human change"][1]
    assert gs["emergency pattern"][0] == "hold" and "farhana.akter" in gs["emergency pattern"][1]
    assert gs["approval"] == ("hold", "waiting for one of: platform-demo, em-demo")


def test_g_self_heal_refuses_and_names_the_controller(api):
    d = rollback(api, "G")
    gs = guards(d)
    assert d["verdict"] == "REFUSED" and gs["self-heal owner"][0] == "refuse"
    assert "gitops-sync" in gs["self-heal owner"][1] and "reverted within 30 s" in gs["self-heal owner"][1]
    assert all(gs[n][0] == "not checked" for n in GUARDS[3:])


def test_escalation_is_always_offered_and_allowed(api):
    for sid in ("A", "F", "G", "P", "D"):
        last = api[0].get(f"/scenarios/{sid}/plan").json()["decisions"][-1]
        assert last["action"]["level"] == "escalate" and last["verdict"] == "ALLOWED"


def test_no_incident_means_no_plan(api):
    r = api[0].get("/scenarios/B/plan").json()
    assert r["decisions"] == [] and "canary" in r["no_incident"]
    assert api[0].post("/scenarios/B/plans", json={"actor": "sre-demo"}).status_code == 409


def test_approval_releases_holds_and_is_recorded(api):
    c, action = api[0], rollback(api, "F")["action"]["id"]
    r = c.post("/scenarios/F/approvals", json={"actor": "platform-demo", "action_id": action})
    assert r.status_code == 201 and r.json()["event"]["event_type"] == "approval_granted"
    assert len(r.json()["event"]["note"]["released"]) == 2
    d = rollback(api, "F")
    assert d["verdict"] == "ALLOWED" and guards(d)["approval"] == ("pass", "approved by platform-demo")
    again = c.post("/scenarios/F/approvals", json={"actor": "em-demo", "action_id": action})
    assert again.status_code == 200 and again.json()["event"] is None  # no second approval event
    assert [e["event_type"] for e in c.get("/history/scenario-F").json()] == ["approval_granted"]


def test_approval_rules(api):
    c = api[0]
    held, refused = rollback(api, "F")["action"]["id"], rollback(api, "G")["action"]["id"]
    assert c.post("/scenarios/F/approvals", json={"actor": "sre-demo", "action_id": held}).status_code == 403
    assert c.post("/scenarios/F/approvals", json={"actor": "platform-demo", "action_id": "nope"}).status_code == 404
    r = c.post("/scenarios/G/approvals", json={"actor": "platform-demo", "action_id": refused})
    assert r.status_code == 409 and r.json()["error"] == "ACTION_REFUSED" and "gitops-sync" in r.json()["message"]
    escalate = c.get("/scenarios/F/plan").json()["decisions"][-1]["action"]["id"]
    assert c.post("/scenarios/F/approvals", json={"actor": "platform-demo", "action_id": escalate}).status_code == 409
    assert c.post("/scenarios/F/approvals", json={"actor": "", "action_id": held}).status_code == 422


def test_recording_the_plan_writes_the_statement_events(api):
    c = api[0]
    assert c.post("/scenarios/G/plans", json={"actor": "sre-demo"}).json()["error"] == "INVALID_TRANSITION"
    c.post("/scenarios/G/attributions", json={"actor": "sre-demo"})  # a plan follows an attribution
    c.post("/scenarios/G/plans", json={"actor": "sre-demo"})
    events = c.get("/history/scenario-G").json()
    assert [e["event_type"] for e in events] == ["cause_attributed", "plan_proposed", "action_refused"]
    assert events[2]["note"]["guard"] == "self-heal owner"
    c.post("/scenarios/F/attributions", json={"actor": "sre-demo"})
    c.post("/scenarios/F/plans", json={"actor": "sre-demo"})
    req = [e for e in c.get("/history/scenario-F").json() if e["event_type"] == "approval_requested"]
    assert len(req) == 1 and len(req[0]["note"]["reasons"]) == 2


def test_policy_lives_in_config_not_code(api):
    c, safety = api
    text = safety.read_text(encoding="utf-8")
    safety.write_text(text.replace('"^EMERGENCY-"', '"^SEV0-"'), encoding="utf-8")
    assert guards(rollback(api, "F"))["emergency pattern"][0] == "pass"  # F's message no longer matches
    safety.write_text(text.replace("recent_human_minutes: 30", "recent_human_minutes: 10"), encoding="utf-8")
    assert guards(rollback(api, "A"))["recent human change"][0] == "pass"  # 20 min is no longer recent
    safety.write_text(text.replace("autonomy_level: L2", "autonomy_level: L0"), encoding="utf-8")
    assert {d["verdict"] for d in c.get("/scenarios/A/plan").json()["decisions"]} == {"REFUSED"}  # kill switch


@pytest.mark.parametrize("old, new, expect", [
    ("autonomy_level: L2", "autonomy_level: L9", "autonomy_level must be one of"),
    ('emergency_pattern: "^EMERGENCY-"', 'emergency_pattern: "(["', "not a valid regular expression"),
    ("recent_human_minutes: 30", "recent_human_minutes: thirty", "recent_human_minutes must be set"),
    ("ladder: [retry, refresh, circuit-break, fall back, roll back, quarantine, escalate]", "ladder: [retry]",
     "ladder must include"),
])
def test_broken_safety_config_is_422_then_recovers(api, old, new, expect):
    c, safety = api
    good = safety.read_text(encoding="utf-8")
    assert old in good
    safety.write_text(good.replace(old, new), encoding="utf-8")
    r = c.get("/scenarios/A/plan")
    assert r.status_code == 422 and r.json()["error"] == "CONFIG_INVALID" and expect in r.json()["message"]
    safety.write_text(good, encoding="utf-8")
    assert c.get("/scenarios/A/plan").status_code == 200


def test_live_safety_config_is_valid():
    assert load_safety(SAFETY.parent.parent / "app" / "config" / "safety.yaml").ladder
