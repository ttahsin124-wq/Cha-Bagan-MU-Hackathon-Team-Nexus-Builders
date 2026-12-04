"""Loads fixtures/scenario-*.compact.json (Appendix A.2) into core records, timestamps in UTC."""
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.model import MetricSample, Request


@dataclass
class Fixture:
    scenario: str
    title: str
    start: datetime
    end: datetime
    requests: list[Request]
    metrics: list[MetricSample]


def load_fixture(path: str | Path) -> Fixture:
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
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
    scenario = data.get("scenario") or path.name.split(".")[0].removeprefix("scenario-")
    return Fixture(scenario, data.get("title", scenario), start, end, requests, metrics)
