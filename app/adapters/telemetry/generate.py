"""A new incident from a form: the user gives counts and changes, this writes the compact fixture document
(statement Appendix A.2) that every other part of the system already reads. Request rows, edge metrics, proxy logs,
trace spans, the GitOps controller and the recovery outcome are derived from the numbers, so the request path and
the metric path agree. shortcut: one 5-minute window, one service; the official fixtures carry more variety.
"""
from collections import Counter
from datetime import datetime, timedelta, timezone

from app.core.attribution.attribute import MECHANISMS
from tools.make_fixtures import COLUMNS, build

WINDOW = 300  # seconds
SERVICE = "payments-api"  # the only service app/config/slo.yaml defines an objective for


def incident_fixture(scenario: str, form: dict, end: datetime | None = None) -> dict:
    """form: title, total, errors, canary_errors, rate_limited, retried_errors, flag, status, upstream,
    log_lines, signal_value, traced, self_heal, recovery_errors, changes [{commit, author, minutes_ago, kind,
    target, field, old, new, message}]. Validation of ranges happens in the API model."""
    end = (end or datetime.now(timezone.utc)).replace(microsecond=0)
    start = end - timedelta(seconds=WINDOW)
    at = lambda seconds: (start + timedelta(seconds=seconds)).isoformat()
    f = form
    failing = f["errors"] + f["canary_errors"] + f["rate_limited"] + f["retried_errors"]
    groups = [(f["errors"], "error", False, False, 0), (f["canary_errors"], "error", True, False, 0),
              (f["rate_limited"], "error", False, True, 0), (f["retried_errors"], "error", False, False, 2),
              (f["total"] - failing, "success", False, False, 0)]
    rows = build([g for g in groups if g[0] > 0], seed=0)
    for r in rows:  # build() spreads rows at 100 per second; fold them into this window
        r[0] = r[0] * WINDOW // max(1, (f["total"] + 99) // 100)

    upstream, flag, status = f["upstream"], f["flag"], f["status"]
    first = [r for r in rows if r[4] == 1]
    total, errs = Counter(), Counter()
    for _, _, _, outcome, _, canary, rejected, _ in first:
        key = ("canary" if canary else "stable", "true" if rejected else "false")
        total[key] += 1
        if outcome != "success":
            errs[key + ("429" if rejected else str(status),)] += 1
    series = []

    def metric(name, labels, value):
        series.append({"id": f"MET-{len(series) + 1:03d}", "name": name, "labels": {"service": SERVICE, **labels},
                       "window_start": start.isoformat(), "window_end": end.isoformat(), "value": value})

    for (rollout, limited), v in sorted(total.items()):
        metric("http_requests_total", {"rollout": rollout, "rate_limited": limited}, v)
    for (rollout, limited, st), v in sorted(errs.items()):
        metric("http_requests_errors_total", {"rollout": rollout, "rate_limited": limited, "status": st}, v)
    metric("upstream_rq_total", {"cluster": upstream}, len(rows))
    metric("upstream_rq_retry", {"cluster": upstream}, len(rows) - len(first))
    if flag in MECHANISMS and f["signal_value"] > 0:  # the distinguishing metric of the failure mode
        for name in MECHANISMS[flag][1]:
            metric(name, {"cluster": upstream}, f["signal_value"])

    n = f["log_lines"]
    logs = [{"id": f"LOG-{i:03d}", "timestamp": at(i * (WINDOW // max(1, n + 1))), "service": SERVICE,
             "upstream": upstream, "status": status, "flags": flag} for i in range(1, n + 1)]
    kind = "SERVER" if flag == "RL" else "CLIENT"
    spans = [{"id": f"SPN-{i:03d}", "trace_id": f"trace-{i:03d}", "service": SERVICE, "kind": kind, "peer": upstream,
              "status": status, "flags": flag} for i in range(1, 4)] if f["traced"] else []
    if flag == "-" and f["traced"]:  # a genuine upstream error: the upstream's own SERVER span failed too
        spans += [{"id": "SPN-004", "trace_id": "trace-001", "service": upstream, "kind": "SERVER", "peer": SERVICE,
                   "status": status, "flags": "-"}]
    changes = [{"id": f"CHG-{i:03d}", "commit": c["commit"], "author": c["author"],
                "timestamp": (end - timedelta(minutes=c["minutes_ago"])).isoformat(), "target": c["target"],
                "kind": c["kind"], "field": c["field"], "old": c["old"], "new": c["new"], "message": c["message"]}
               for i, c in enumerate(f["changes"], start=1)]
    recovery = [{"kind": c["kind"], "target": c["target"], "field": c["field"], "value": c["old"],
                 "requests": f["total"], "errors": f["recovery_errors"]} for c in f["changes"][:1]]
    return {"scenario": scenario, "title": f["title"], "synthetic": True, "source": "form",
            "window": {"start": start.isoformat(), "end": end.isoformat()},
            "request_observations": {"columns": COLUMNS, "rows": rows},
            "metric_series": series,
            "evidence": {"changes": changes, "logs": logs, "spans": spans, "recovery": recovery,
                         "controllers": [{"name": "gitops-sync", "repository": "infra/mesh",
                                          "self_heal": f["self_heal"], "revert_seconds": 30, "deny_windows": []}]}}
