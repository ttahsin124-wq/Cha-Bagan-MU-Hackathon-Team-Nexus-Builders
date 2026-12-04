"""Feature 1 end to end: fixture file -> store -> API, both data paths, config change, audit, restart."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from tools.make_fixtures import main as make_fixtures
from tools.replay import seed

CONFIG = Path(__file__).resolve().parent / "slo.test.yaml"  # fixed answer key; app/config/slo.yaml is for live edits


@pytest.fixture(scope="module")
def fixtures_dir(tmp_path_factory):
    return make_fixtures(tmp_path_factory.mktemp("fx"))


@pytest.fixture
def env(tmp_path, fixtures_dir):
    db, cfg = tmp_path / "ops.db", tmp_path / "slo.yaml"
    cfg.write_text(CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
    seed(str(fixtures_dir), str(db))
    return db, cfg


def client(env):
    return TestClient(create_app(str(env[0]), str(env[1])))


@pytest.mark.parametrize("sid, dashboard, user_visible", [
    ("A", 0.142, 0.142), ("B", 4261 / 30000, 181 / 25920), ("C", 0.30, 0.0), ("D", 0.04, 0.04)])
def test_both_paths_agree_and_dashboard_differs(env, sid, dashboard, user_visible):
    r = client(env).get(f"/scenarios/{sid}/slo").json()
    assert r["request_path"]["error_rate"] == pytest.approx(user_visible)
    assert r["metric_path"]["error_rate"] == pytest.approx(user_visible)
    assert r["metric_path"]["error_rate_unfiltered"] == pytest.approx(dashboard)
    assert r["paths_agree"] is True


def test_scenario_b_does_not_page_and_names_the_canary(env):
    ev = client(env).get("/scenarios/B/slo").json()["request_path"]
    assert not ev["pages"]
    canary = next(e for e in ev["exclusions"] if e["rule"] == "canary")
    assert canary["removed"] == 4080


def test_objective_change_in_config_recomputes_without_reingest(env):
    c = client(env)
    assert c.get("/scenarios/A/slo").json()["request_path"]["burn_rate"] == pytest.approx(142)
    cfg = env[1]
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("objective: 0.999", "objective: 0.99"), encoding="utf-8")
    assert c.get("/scenarios/A/slo").json()["request_path"]["burn_rate"] == pytest.approx(14.2)


@pytest.mark.parametrize("bad, expect", [
    ("objective: 99", "between 0 and 1"), ("objective: 1.0", "between 0 and 1"),
    ("objective: 0", "between 0 and 1"), ("exclusions: [canry]", "unknown exclusion rule")])
def test_wrong_config_gives_a_clear_message_then_recovers(env, bad, expect):
    c, cfg = client(env), env[1]
    good = cfg.read_text(encoding="utf-8")
    key = bad.split(":")[0]
    cfg.write_text("\n".join(f"    {bad}" if line.strip().startswith(key + ":") else line
                             for line in good.splitlines()), encoding="utf-8")
    r = c.get("/scenarios/A/slo")
    assert r.status_code == 422 and r.json()["error"] == "CONFIG_INVALID" and expect in r.json()["message"]
    cfg.write_text(good, encoding="utf-8")
    assert c.get("/scenarios/A/slo").status_code == 200


@pytest.mark.parametrize("old, new, expect", [
    ("    window_days: 30\n", "", "missing 'window_days'"),
    ("long: 1h", "long: 90", "must look like 5m, 1h or 3d"),
    ("long: 1h", "long: 1w", "must look like 5m, 1h or 3d"),
    ("exclusions: [canary, rate_limited, retry_attempt]", "exclusions: canary", "must be a list"),
    ("assume_clean_history: true", "assume_clean_history: maybe", "true or false"),
    ("  payments-api:", "payments-api:\n  :", "not valid YAML"),
])
def test_broken_config_never_crashes(env, old, new, expect):
    c, cfg = client(env), env[1]
    good = cfg.read_text(encoding="utf-8")
    assert old in good
    cfg.write_text(good.replace(old, new, 1), encoding="utf-8")
    r = c.get("/scenarios/A/slo")
    assert r.status_code == 422 and r.json()["error"] == "CONFIG_INVALID" and expect in r.json()["message"]
    cfg.write_text(good, encoding="utf-8")
    assert c.get("/scenarios/A/slo").status_code == 200


def test_evaluation_is_audited_and_survives_restart(env):
    c = client(env)
    assert c.post("/scenarios/B/evaluations", json={"actor": "sre-demo"}).status_code == 201
    c2 = client(env)  # new app on the same database = restart
    events = c2.get("/history/scenario-B").json()
    assert [e["event_type"] for e in events] == ["indicator_computed"]
    assert events[0]["actor"] == "sre-demo" and events[0]["note"]["excluded"]["canary"] == 4080


def test_reseeding_adds_nothing(env, fixtures_dir):
    assert all(line.endswith(": 0 new records") for line in seed(str(fixtures_dir), str(env[0])))


def test_unknown_ids_are_404_not_guessed(env):
    c = client(env)
    r = c.get("/scenarios/Z/slo")
    assert r.status_code == 404 and r.json()["error"] == "NOT_FOUND"
    assert c.get("/scenarios/A/slo", params={"service": "fx-rates-cache"}).status_code == 404


def test_empty_actor_is_rejected(env):
    assert client(env).post("/scenarios/A/evaluations", json={"actor": ""}).status_code == 422


def test_toggling_a_rule_recomputes_both_paths_without_touching_config(env):
    c = client(env)
    before = env[1].read_text(encoding="utf-8")
    r = c.get("/scenarios/B/slo", params={"exclusions": "rate_limited,retry_attempt"}).json()  # canary off
    assert r["request_path"]["error_rate"] == pytest.approx(4261 / 30000)
    assert r["metric_path"]["error_rate"] == pytest.approx(4261 / 30000)
    assert r["overridden"] is True and r["configured_exclusions"] == ["canary", "rate_limited", "retry_attempt"]
    assert {a["rule"]: a["applied"] for a in r["available_exclusions"]} == {
        "canary": False, "rate_limited": True, "retry_attempt": True}
    assert env[1].read_text(encoding="utf-8") == before
    back = c.get("/scenarios/B/slo").json()  # no override = config again
    assert back["request_path"]["error_rate"] == pytest.approx(181 / 25920) and back["overridden"] is False


def test_all_rules_off_shows_the_dashboard_number(env):
    r = client(env).get("/scenarios/C/slo", params={"exclusions": ""}).json()
    assert r["request_path"]["error_rate"] == pytest.approx(0.30)
    assert r["request_path"]["error_rate"] == pytest.approx(r["request_path"]["error_rate_unfiltered"])


def test_unknown_rule_in_toggle_is_422(env):
    r = client(env).get("/scenarios/B/slo", params={"exclusions": "canry"})
    assert r.status_code == 422 and r.json()["error"] == "VALIDATION" and "canry" in r.json()["message"]


def test_recorded_evaluation_keeps_the_toggled_rules(env):
    c = client(env)
    c.post("/scenarios/B/evaluations", json={"actor": "sre-demo", "exclusions": []})
    note = c.get("/history/scenario-B").json()[-1]["note"]
    assert note["overridden"] is True and note["excluded"] == {}
    assert note["burn_rate"] == pytest.approx(4261 / 30000 / 0.001)


def test_different_seed_shuffles_rows_but_gives_the_same_answers(tmp_path):
    from app.adapters.config import load_policy
    from app.adapters.telemetry.fixture import load_fixture
    from app.core.slo.compute import evaluate
    a, b = make_fixtures(tmp_path / "s0", seed=0), make_fixtures(tmp_path / "s7", seed=7)
    fa, fb = load_fixture(a / "scenario-B.compact.json"), load_fixture(b / "scenario-B.compact.json")
    assert [r.outcome for r in fa.requests[:200]] != [r.outcome for r in fb.requests[:200]]
    p = load_policy("payments-api", CONFIG)
    ea, eb = evaluate(fa.requests, p, fa.start, fa.end), evaluate(fb.requests, p, fb.start, fb.end)
    assert ea.error_rate == eb.error_rate and ea.exclusions == eb.exclusions


def test_events_table_is_append_only(env):
    import sqlite3
    c = client(env)
    c.post("/scenarios/A/evaluations", json={})
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        sqlite3.connect(env[0]).execute("DELETE FROM events")


def test_live_config_file_is_valid():
    """Whatever a judge sets in app/config/slo.yaml, it must still load (numbers may differ from the answer key)."""
    from app.adapters.config import load_policy
    assert load_policy("payments-api", CONFIG.parent.parent / "app" / "config" / "slo.yaml").objective > 0
