import json
from datetime import datetime, timezone

from app.adapters.telemetry.fixture import load_fixture


def test_compact_fixture_becomes_utc_requests(tmp_path):
    f = tmp_path / "scenario-X.compact.json"
    f.write_text(json.dumps({
        "window": {"start": "2026-12-03T02:00:00+06:00", "end": "2026-12-03T02:05:00+06:00"},
        "request_observations": {
            "columns": ["timestamp", "route", "service", "outcome", "attempt_number",
                        "is_canary", "mesh_rejected", "latency_ms"],
            "rows": [[0, "/v1/payments/charge", "payments-api", "success", 1, False, False, 52],
                     [61, "/v1/payments/charge", "payments-api", "error", 2, True, False, 9]],
        },
    }))
    fx = load_fixture(f)
    reqs, start, end = fx.requests, fx.start, fx.end
    assert fx.scenario == "X" and fx.metrics == []
    assert start == datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)
    assert (end - start).total_seconds() == 300
    assert [r.id for r in reqs] == ["REQ-00001", "REQ-00002"]
    assert reqs[1].timestamp == datetime(2026, 12, 2, 20, 1, 1, tzinfo=timezone.utc)
    assert reqs[1].is_canary and not reqs[1].good
