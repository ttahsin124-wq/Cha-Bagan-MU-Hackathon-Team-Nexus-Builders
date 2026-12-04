"""Feature 2: exact causal chain proof, or "insufficient evidence" at the first unproven link."""
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from adapters.fixtures.loader import load_fixture
from api.main import create_app
from core.attribute import attribute, unknown_evidence
from scripts.make_fixtures import main as make_fixtures
from scripts.seed import seed
from tests.test_feature1 import CONFIG


@pytest.fixture(scope="module")
def fixtures_dir(tmp_path_factory):
    return make_fixtures(tmp_path_factory.mktemp("fx2"))


@pytest.fixture
def a(fixtures_dir):
    fx = load_fixture(fixtures_dir / "scenario-A.compact.json")
    return dict(logs=fx.logs, metrics=fx.metrics, spans=fx.spans, changes=fx.changes)


def chain(ev, **override):
    return attribute("payments-api", **{**ev, **override})


def test_scenario_a_proves_every_link_from_commit_to_failure(a):
    c = chain(a)
    assert c.confidence == "supported" and c.missing is None
    assert [link.step for link in c.links] == ["change", "field", "flag", "signal", "span"]
    assert "a41f9c2" in c.links[0].claim and "200 → 20" in c.links[1].claim
    assert c.failure_mode == "upstream connection pool overflow" and c.upstream == "ledger-service"
    assert c.flag_counts == {"UO": 30, "UH": 2}  # every 503/429 classified by flag
    assert all(link.evidence for link in c.links)
    assert unknown_evidence(c, {x.id for xs in a.values() for x in xs}) == []


def test_mechanism_beats_recency_and_names_match_exactly(a):
    reasons = {r.id: r.reason for r in chain(a).ruled_out}
    assert "cannot produce flag UO" in reasons["CHG-003"]  # most recent change, wrong field
    assert "targets fx-rates-cache" in reasons["CHG-002"]  # right field, different service


@pytest.mark.parametrize("drop, missing", [
    ("logs", "proxy log lines"), ("metrics", "metric upstream_rq_pending_overflow"),
    ("spans", "trace span"), ("changes", "config change to ledger-service")])
def test_missing_link_breaks_the_chain(a, drop, missing):
    c = chain(a, **{drop: []})
    assert c.confidence == "insufficient" and missing in c.missing
    assert c.explanation.startswith("insufficient evidence: missing")


def test_pool_overflow_is_contradicted_if_the_upstream_received_the_request(a):
    reached = [replace(s, id=f"X-{s.id}", service="ledger-service", kind="SERVER") for s in a["spans"]]
    c = chain(a, spans=a["spans"] + reached)
    assert c.confidence == "insufficient" and "no ledger-service SERVER span" in c.missing


def test_change_after_onset_is_ruled_out(a):
    late = [replace(c, timestamp=c.timestamp.replace(hour=23)) if c.id == "CHG-001" else c for c in a["changes"]]
    c = chain(a, changes=late)
    assert c.confidence == "insufficient" and any("after the failure" in r.reason for r in c.ruled_out)


def test_two_changes_with_the_same_mechanism_are_correlated_not_guessed(a):
    twin = replace(a["changes"][0], id="CHG-009", commit="b00b5e1",
                   field="trafficPolicy.connectionPool.http.http1MaxPendingRequests")
    c = chain(a, changes=a["changes"] + [twin])
    assert c.confidence == "correlated" and c.links[0].step == "change"
    assert set(c.links[0].evidence) == {"CHG-001", "CHG-009"}


def test_unknown_flag_is_insufficient_not_guessed(a):
    c = chain(a, logs=[replace(x, flags="ZZ") for x in a["logs"]])
    assert c.confidence == "insufficient" and "'ZZ'" in c.missing


@pytest.fixture
def api(tmp_path, fixtures_dir):
    db, cfg = tmp_path / "ops.db", tmp_path / "slo.yaml"
    cfg.write_text(CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
    seed(str(fixtures_dir), str(db))
    return TestClient(create_app(str(db), str(cfg)))


def test_api_returns_chain_with_openable_evidence(api):
    r = api.get("/scenarios/A/causal-chain").json()
    assert r["confidence"] == "supported"
    cited = {i for link in r["links"] for i in link["evidence"]}
    assert cited <= set(r["evidence"])  # every link opens the record behind it
    assert r["evidence"]["CHG-001"]["commit"] == "a41f9c2"


def test_api_scenario_c_is_rate_limit_shed(api):
    r = api.get("/scenarios/C/causal-chain").json()
    assert r["confidence"] == "supported" and r["failure_mode"] == "rate-limit shed"


def test_api_without_evidence_says_insufficient(api):
    r = api.get("/scenarios/B/causal-chain").json()
    assert r["confidence"] == "insufficient" and r["links"] == []


def test_api_unknown_ids_are_404(api):
    assert api.get("/scenarios/Z/causal-chain").status_code == 404
    assert api.get("/scenarios/A/causal-chain", params={"service": "fx-rates-service"}).status_code == 404
