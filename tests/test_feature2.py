"""Feature 2: exact causal chain proof, or "insufficient evidence" at the first unproven link."""
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.adapters.telemetry.fixture import load_fixture
from app.api.main import create_app
from app.core.attribution.attribute import attribute, unknown_evidence
from tools.make_fixtures import main as make_fixtures
from tools.replay import seed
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
    ("logs", "proxy log lines"), ("metrics", "metric upstream_cx_overflow or upstream_rq_pending_overflow"),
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


def test_api_scenario_c_is_rate_limit_shed_and_no_incident(api):
    r = api.get("/scenarios/C/causal-chain").json()
    assert r["confidence"] == "supported" and r["failure_mode"] == "rate-limit shed"  # shown for information
    assert "mesh local rate limiter" in r["no_incident"]  # users are fine: nothing to attribute or act on


def test_scenario_b_spike_is_the_canary_not_the_service(api):
    r = api.get("/scenarios/B/causal-chain").json()
    assert "active canary route" in r["no_incident"] and "Not a payments-api fault" in r["no_incident"]
    assert r["cause"] is None


def test_attribution_runs_when_a_short_window_crosses_its_threshold(api):
    for sid in ("A", "D", "P"):  # A and D only WATCH under assume_clean_history, but the short window crossed
        assert api.get(f"/scenarios/{sid}/causal-chain").json()["no_incident"] is None


def test_blind_spot_declines_and_lists_everything_missing(api):
    r = api.get("/scenarios/P/causal-chain").json()  # Section 21 P: logs exist, the rest is gone
    assert r["confidence"] == "insufficient" and r["cause"] is None
    assert r["failure_mode"] == "upstream connection pool overflow"  # the log lines do say UO
    assert [link["step"] for link in r["links"]] == ["flag"]
    for gap in ("metric upstream_cx_overflow", "trace span", "config change to ledger-service"):
        assert gap in r["missing"]


def test_scenario_a_cites_the_distinguishing_metric_and_its_leading_indicator(a):
    signal = next(link for link in chain(a).links if link.step == "signal").claim
    assert "upstream_cx_overflow" in signal and "(distinguishing metric)" in signal
    assert "upstream_rq_pending_overflow" in signal and "(leading indicator)" in signal


def test_api_unknown_ids_are_404(api):
    assert api.get("/scenarios/Z/causal-chain").status_code == 404
    assert api.get("/scenarios/A/causal-chain", params={"service": "fx-rates-service"}).status_code == 404


def test_supported_cause_names_object_field_values_commit_and_a_ruled_out_alternative(a):
    only_real = [x for x in a["changes"] if x.id == "CHG-001"]  # no other change to rule out
    c = chain(a, changes=only_real)
    assert c.confidence == "supported"
    assert (c.cause.kind, c.cause.target, c.cause.old, c.cause.new, c.cause.commit) == (
        "DestinationRule", "ledger-service", "200", "20", "a41f9c2")
    assert c.cause.field.endswith("maxConnections")
    assert any("genuine upstream error" in r.reason for r in c.ruled_out)  # "overflowing" vs "down"
    assert any("(UH)" in r.reason for r in c.ruled_out)  # the 2 host-ejection lines are a minority
    assert "BST" in c.links[0].claim and "UTC" not in c.explanation


def test_genuine_upstream_error_is_named_and_not_blamed_on_a_config_field(a):
    logs = [replace(x, flags="-", status=503) for x in a["logs"]]
    own = [replace(s, id=f"G-{s.id}", service="ledger-service", kind="SERVER", status=503) for s in a["spans"]]
    c = chain(a, logs=logs, spans=a["spans"] + own)
    assert c.failure_mode == "genuine upstream error" and c.confidence == "insufficient" and c.cause is None
    assert "no mesh field is to blame" in c.missing and [link.step for link in c.links] == ["flag", "span"]
    c = chain(a, logs=logs)  # no SERVER span returning 503: cannot even confirm the upstream failed
    assert c.confidence == "insufficient" and "SERVER span returning 503" in c.missing


def test_recording_writes_cause_attributed_or_cause_declined(api):
    r = api.post("/scenarios/A/attributions", json={"actor": "sre-demo"})
    assert r.status_code == 201 and r.json()["event"]["event_type"] == "cause_attributed"
    api.post("/scenarios/P/attributions", json={"actor": "sre-demo"})
    a_note = api.get("/history/scenario-A").json()[-1]["note"]
    assert (a_note["previous_value"], a_note["current_value"], a_note["change_event"]) == ("200", "20", "a41f9c2")
    p = api.get("/history/scenario-P").json()[-1]
    assert p["event_type"] == "cause_declined" and p["note"]["review_requested"] is True
    b = api.post("/scenarios/B/attributions", json={"actor": "sre-demo"})  # not burning: nothing to record
    assert b.status_code == 409 and b.json()["error"] == "NOT_BURNING"
    assert api.get("/history/scenario-B").json() == []
    assert api.get("/scenarios/A/causal-chain").status_code == 200
    assert len(api.get("/history/scenario-A").json()) == 1  # reading the chain never writes history


def test_parallel_requests_never_see_each_others_rows(api):
    from concurrent.futures import ThreadPoolExecutor
    urls = ["/scenarios/A/slo", "/scenarios/A/causal-chain", "/scenarios/C/causal-chain", "/history/scenario-A"] * 10
    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(lambda u: api.get(u).status_code, urls))
    assert codes == [200] * len(urls)
