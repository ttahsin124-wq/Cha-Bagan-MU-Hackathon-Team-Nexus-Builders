"""Loads fixtures/scenario-*.compact.json (Appendix A.2) into core records, timestamps in UTC."""
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.core.model import Change, Controller, LogLine, MetricSample, Request, Span


@dataclass
class Fixture:
    scenario: str
    title: str
    start: datetime
    end: datetime
    requests: list[Request]
    metrics: list[MetricSample]
    changes: list[Change] = field(default_factory=list)
    logs: list[LogLine] = field(default_factory=list)
    spans: list[Span] = field(default_factory=list)
    controllers: list[Controller] = field(default_factory=list)
    recovery: list[dict] = field(default_factory=list)  # what the indicator does after a config change (sim cluster)
    pods: list[dict] = field(default_factory=list)  # feature 8, optional: replica readiness


def load_fixture(path: str | Path) -> Fixture:
    path = Path(path)
    return parse_fixture(json.loads(path.read_text(encoding="utf-8")), path.name.split(".")[0].removeprefix("scenario-"))


def parse_fixture(data: dict, default_id: str = "") -> Fixture:
    """The compact fixture format (statement Appendix A.2) from a dict: a file, an upload or a generated incident.
    Raises KeyError / ValueError / TypeError on a malformed document."""
    # shortcut: "window.start"/"window.end" key names inferred from statement A.1-A.2; check against the official files.
    start = datetime.fromisoformat(data["window"]["start"]).astimezone(timezone.utc)
    end = datetime.fromisoformat(data["window"]["end"]).astimezone(timezone.utc)
    obs = data["request_observations"]
    cols = obs["columns"]
    requests = []
    for n, row in enumerate(obs["rows"], start=1):
        r = dict(zip(cols, row))
        requests.append(Request(
            id=f"REQ-{n:05d}",
            timestamp=start + timedelta(seconds=r["timestamp"]),
            route=r["route"], service=r["service"], outcome=r["outcome"],
            attempt_number=int(r["attempt_number"]), is_canary=bool(r["is_canary"]),
            mesh_rejected=bool(r["mesh_rejected"]), latency_ms=int(r["latency_ms"]),
        ))
    metrics = [MetricSample(m["id"], m["name"], {k: str(v) for k, v in m.get("labels", {}).items()}, float(m["value"]))
               for m in data.get("metric_series", [])]
    scenario = data.get("scenario") or default_id
    ev = data.get("evidence", {})  # optional: feature 2 evidence

    def utc(ts):
        return datetime.fromisoformat(ts).astimezone(timezone.utc)

    changes = [Change(c["id"], c["commit"], c["author"], utc(c["timestamp"]), c["target"], c["kind"], c["field"],
                      str(c["old"]), str(c["new"]), c["message"]) for c in ev.get("changes", [])]
    logs = [LogLine(x["id"], utc(x["timestamp"]), x["service"], x["upstream"], int(x["status"]), x["flags"])
            for x in ev.get("logs", [])]
    spans = [Span(s["id"], s["trace_id"], s["service"], s["kind"], s["peer"], int(s["status"]), s["flags"])
             for s in ev.get("spans", [])]
    controllers = [Controller(c["name"], c["repository"], bool(c["self_heal"]), int(c.get("revert_seconds", 0)),
                              tuple((w["start"], w["end"], w.get("reason", "")) for w in c.get("deny_windows", [])))
                   for c in ev.get("controllers", [])]  # optional: feature 3 cluster state
    recovery = [{"kind": r["kind"], "target": r["target"], "field": r["field"], "value": str(r["value"]),
                 "requests": int(r["requests"]), "errors": int(r["errors"])} for r in ev.get("recovery", [])]
    pods = [{"name": p["name"], "service": p["service"], "ready": bool(p["ready"]), "status": p.get("status", ""),
             "restarts": int(p.get("restarts", 0))} for p in ev.get("pods", [])]
    return Fixture(scenario, data.get("title", scenario), start, end, requests, metrics, changes, logs, spans,
                   controllers, recovery, pods)
