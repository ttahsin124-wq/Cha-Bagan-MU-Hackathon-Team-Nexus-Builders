"""Feature 4: cost of waiting vs cost of acting -> act, wait or page, always agreeing with the safety chain."""
import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.core.safety.chain import Action, Decision, GuardResult
from app.core.safety.cost import weigh
from tools.make_fixtures import main as make_fixtures
from tools.replay import seed
from tests.test_feature1 import CONFIG
from tests.test_feature3 import SAFETY

FIX = Action("rollback:x", "roll back", "Set maxConnections back to 200", "DestinationRule", "ledger-service",
             "maxConnections", "200", "idempotent", True, "set it back", 1, "1 object", "CHG-001")
PAGE = Action("escalate:x", "escalate", "Page rafi.ahmed", None, None, None, None, "idempotent", True, "", 0, "none", None)


def decisions(verdict, *guards):
    page = Decision(PAGE, "ALLOWED", (), "every guard passed")
    return [Decision(FIX, verdict, tuple(GuardResult(g, s, r) for g, s, r in guards), guards[0][2] if guards else ""),
            page]


def w(ds, wait=10, burn=142.0, remaining=0.99):
    return weigh(burn, 30, remaining, wait, ds)


def test_cost_is_burn_rate_times_minutes_over_the_window():
    r = w(decisions("ALLOWED"))
    assert r.budget_per_minute == pytest.approx(142 / 43200)  # README: 0.33% of the budget per minute
    assert r.cost_of_waiting == pytest.approx(142 * 10 / 43200)  # README: 3.3% for 10 minutes
    assert r.budget_remaining_after_wait == pytest.approx(0.99 - 142 * 10 / 43200)
    assert w(decisions("ALLOWED"), wait=5).cost_of_waiting == pytest.approx(r.cost_of_waiting / 2)


def test_allowed_fix_means_act():
    r = w(decisions("ALLOWED"))
    assert r.recommendation == "act" and r.acting_risks == () and "3.29%" in r.reason


def test_held_fix_means_page_with_every_hold_reason_but_not_the_approval_line():
    r = w(decisions("HELD", ("recent human change", "hold", "rafi.ahmed changed it 20 min ago"),
                    ("emergency pattern", "hold", "matches EMERGENCY-"),
                    ("approval", "hold", "waiting for one of: platform-demo")))
    assert r.recommendation == "page" and r.fix_verdict == "HELD"
    assert r.acting_risks == ("rafi.ahmed changed it 20 min ago", "matches EMERGENCY-")
    assert "Page rafi.ahmed" in r.reason


def test_refused_fix_means_page_and_names_the_refusal():
    r = w(decisions("REFUSED", ("self-heal owner", "refuse", "gitops-sync has self-heal")))
    assert r.recommendation == "page" and "refused: gitops-sync" in r.reason


def test_no_proven_cause_means_page_not_guess():
    r = w([Decision(PAGE, "ALLOWED", (), "")])
    assert r.recommendation == "page" and r.fix is None


def test_nothing_burning_means_wait():
    assert w([], burn=0.7).recommendation == "wait"


def test_budget_running_out_is_said_plainly():
    assert "uses up what is left" in w(decisions("ALLOWED"), remaining=0.01).reason


def test_only_5_or_10_minutes():
    with pytest.raises(ValueError):
        w(decisions("ALLOWED"), wait=7)


@pytest.fixture
def api(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("f4")
    db, slo, safety = tmp / "ops.db", tmp / "slo.yaml", tmp / "safety.yaml"
    slo.write_text(CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
    safety.write_text(SAFETY.read_text(encoding="utf-8"), encoding="utf-8")
    seed(str(make_fixtures(tmp / "fx")), str(db))
    return TestClient(create_app(str(db), str(slo), str(safety)))


@pytest.mark.parametrize("sid, rec, verdict", [
    ("A", "page", "HELD"),  # human changed it 20 min ago
    ("B", "wait", None), ("C", "wait", None),  # nothing crosses a page threshold
    ("D", "page", None), ("P", "page", None),  # burning, cause not proven
    ("F", "page", "HELD"),  # recent + emergency change
    ("G", "page", "REFUSED"),  # GitOps self-heal would revert a live fix
    ("H", "act", "ALLOWED")])
def test_each_scenario_agrees_with_the_safety_chain(api, sid, rec, verdict):
    r = api.get(f"/scenarios/{sid}/cost-of-waiting").json()
    assert (r["recommendation"], r["fix_verdict"]) == (rec, verdict), r["reason"]


def test_scenario_a_costs_what_the_readme_says_and_acts_once_approved(api):
    r = api.get("/scenarios/A/cost-of-waiting", params={"wait": 10}).json()
    assert r["cost_of_waiting"] == pytest.approx(0.0329, abs=1e-4)
    fix = next(d for d in api.get("/scenarios/A/plan").json()["decisions"] if d["action"]["kind"])
    assert api.post("/scenarios/A/approvals", json={"actor": "platform-demo", "action_id": fix["action"]["id"]}).status_code == 201
    assert api.get("/scenarios/A/cost-of-waiting").json()["recommendation"] == "act"


def test_api_rejects_other_wait_and_unknown_ids(api):
    r = api.get("/scenarios/A/cost-of-waiting", params={"wait": 7})
    assert r.status_code == 422 and r.json()["error"] == "VALIDATION"
    assert api.get("/scenarios/Z/cost-of-waiting").status_code == 404
