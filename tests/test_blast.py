"""Feature 8 (R3): severity from user-visible impact, the blast radius by name, retry amplification."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from tools.make_fixtures import main as make_fixtures
from tools.replay import seed

HERE = Path(__file__).parent


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    d = tmp_path_factory.mktemp("blast")
    db = d / "ops.db"
    seed(str(make_fixtures(d / "fx")), str(db))
    return TestClient(create_app(str(db), str(HERE / "slo.test.yaml"), str(HERE / "safety.test.yaml")))


def blast(c, sid):
    r = c.get(f"/scenarios/{sid}/blast-radius")
    assert r.status_code == 200, r.text
    return r.json()


def test_e_one_crashed_pod_is_sev2_with_the_pod_named(client):
    b = blast(client, "E")
    assert b["severity"] == "SEV-2" and b["scope"] == "pod"
    crashed = [p["name"] for p in b["pods"]["unready"]]
    assert len(crashed) == 1 and b["radius"] == crashed  # radius limited to that replica
    assert crashed[0] in b["reason"] and "not the cause" in b["reason"]
    assert b["pods"]["total"] == 6 and b["pods"]["ready"] == 5
    assert client.get("/scenarios/E/slo").json()["request_path"]["bad"] == 0  # no budget burn


def test_a_pages_at_sev1_with_the_threshold_shown(client):
    b = blast(client, "A")
    assert b["severity"] == "SEV-1" and b["page_threshold"] == 14.4
    assert f"{b['page_threshold']:g}x" in b["reason"]
    assert b["radius"][-1] == "upstream ledger-service"  # the attributed dependency, nothing wider
    assert all(r["requests"] and 0 <= r["error_rate"] <= 1 for r in b["routes"])


def test_d_amplification_is_internal_over_user_visible(client):
    r = blast(client, "D")["retries"]
    assert r["user_error_rate"] == pytest.approx(0.04)
    assert r["internal_error_rate"] == pytest.approx(r["failed_attempts"] / r["attempts"])
    assert r["amplification_factor"] == pytest.approx(r["internal_error_rate"] / r["user_error_rate"], abs=0.01)
    assert r["attempts_per_failed_request"] == 3 and r["load_amplification"] > 1
    assert r["upstream_rq_retry"] and r["upstream_rq_total"] > r["upstream_rq_retry"]
    assert r["failed_requests"] < r["failed_attempts"]  # the budget is charged once per user request


@pytest.mark.parametrize("sid, severity, scope", [
    ("B", "SEV-2", "canary"), ("C", "SEV-3", "none"), ("P", "UNATTRIBUTED", "service"), ("G", "SEV-1", "service"),
])
def test_severity_follows_impact_not_error_count(client, sid, severity, scope):
    b = blast(client, sid)
    assert (b["severity"], b["scope"]) == (severity, scope)


def test_unknown_scenario_is_404(client):
    assert client.get("/scenarios/nope/blast-radius").status_code == 404
