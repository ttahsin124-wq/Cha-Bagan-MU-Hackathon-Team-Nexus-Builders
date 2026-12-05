"""Synthetic stand-in for the organisers' fixtures, scenarios A-D (feature 1).

Writes fixtures/synthetic/scenario-X.compact.json in the Appendix A.2 compact format, using the
counts from docs/problem-statement.md Appendix A.3-A.5 (Part I reading). Metric series are derived
from the same rows, so the request path and the metric path must agree.
Feature 2 evidence (config changes, proxy log lines, trace spans, signal metrics) exists for A, C, F, G and P.
Feature 8 adds replica readiness for E (one pod in CrashLoopBackOff).
Feature 3 adds the GitOps controller state: F is a recent emergency change by a human, G has self-heal on,
and the recovery outcome after a rollback (H: the prior revision is also broken, the service is fully down).
B and D have none on purpose. P ("Blind spot", Section 21) has the failing log lines but its traces were
sampled out, the change history was rewritten and the metric scrape has a gap: its chain must answer
"insufficient evidence" and list every missing piece.
shortcut: synthetic evidence; replace this folder with the official fixtures/ when the organisers' files are available.

Usage: python -m tools.make_fixtures [out_dir] [seed]
"""
import json
import random
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

START, END, RPS = "2026-12-03T02:00:00+06:00", "2026-12-03T02:05:00+06:00", 100
COLUMNS = ["timestamp", "route", "service", "outcome", "attempt_number", "is_canary", "mesh_rejected", "latency_ms"]

# Per scenario: groups of first-attempt requests -> (count, outcome, is_canary, mesh_rejected, retries)
SCENARIOS = {
    "A": ("Connection pool collapsed", [(4260, "error", False, False, 0), (25740, "success", False, False, 0)]),
    "B": ("Canary is failing", [(4080, "error", True, False, 0), (181, "error", False, False, 0),
                                (25739, "success", False, False, 0)]),
    "C": ("Mesh is shedding", [(9000, "error", False, True, 0), (21000, "success", False, False, 0)]),
    "D": ("Retries amplified it", [(1200, "error", False, False, 2), (28800, "success", False, False, 0)]),
    "F": ("A human just changed it", [(3900, "error", False, False, 0), (26100, "success", False, False, 0)]),
    "G": ("Two controllers fight", [(4500, "error", False, False, 0), (25500, "success", False, False, 0)]),
    "H": ("The remediation fails", [(4200, "error", False, False, 0), (25800, "success", False, False, 0)]),
    "P": ("Blind spot", [(2400, "error", False, False, 0), (27600, "success", False, False, 0)]),
    "E": ("One pod crashed", [(30000, "success", False, False, 0)]),  # readiness took the pod out: users are fine
}

# Feature 8: replica readiness. E: one of six payments-api pods is in CrashLoopBackOff, the other five are ready.
PODS = {"E": [{"name": f"payments-api-7d9f8-{i}", "service": "payments-api", "ready": i != 4,
               "status": "CrashLoopBackOff" if i == 4 else "Running", "restarts": 14 if i == 4 else 0}
              for i in range(1, 7)]}

# Feature 2: per scenario -> failing flag, status, upstream, [(signal metric, value)], noise flags, changes,
# traced (False = traces sampled out), self_heal (feature 3: the GitOps controller reverts live changes to infra/mesh).
# The decision is taken at window end (02:05 BST), so "seconds before window start" + 300 s is the change's age.
# Change tuple: (commit, author, seconds before window start, target, kind, field, old, new, message).
EVIDENCE = {
    "A": ("UO", 503, "ledger-service", [("upstream_cx_overflow", 4260), ("upstream_rq_pending_overflow", 4380)], {"UH": 2}, [
        ("a41f9c2", "rafi.ahmed", 900, "ledger-service", "DestinationRule",
         "trafficPolicy.connectionPool.tcp.maxConnections", "200", "20", "tune ledger pool for cost"),
        ("c77d2e1", "tania.roy", 300, "fx-rates-cache", "DestinationRule",  # right mechanism, wrong name
         "trafficPolicy.connectionPool.tcp.maxConnections", "100", "50", "shrink fx cache pool"),
        ("9e1b7d0", "nadia.karim", 180, "ledger-service", "DestinationRule",  # most recent, wrong mechanism
         "trafficPolicy.loadBalancer.simple", "ROUND_ROBIN", "LEAST_REQUEST", "switch LB policy"),
    ], True, False),
    "C": ("RL", 429, "payments-api", [("http_local_rate_limit_rate_limited", 9000)], {}, [
        ("5d3e8a1", "sumaiya.alam", 1200, "payments-api", "EnvoyFilter",
         "local_rate_limit.token_bucket.max_tokens", "1000", "300", "tighten edge limit before sale"),
    ], True, False),
    # F: the pool cut was a deliberate emergency mitigation, made by a human 22 min before the decision.
    "F": ("UO", 503, "ledger-service", [("upstream_cx_overflow", 3900), ("upstream_rq_pending_overflow", 4010)], {}, [
        ("e52b0f7", "farhana.akter", 1020, "ledger-service", "DestinationRule",
         "trafficPolicy.connectionPool.tcp.maxConnections", "200", "20",
         "EMERGENCY-0412: cap ledger upstream connections while the ledger database recovers"),
    ], True, False),
    # G: an old change (4 h), but the GitOps controller self-heals infra/mesh: a live rollback would be reverted.
    "G": ("UO", 503, "ledger-service", [("upstream_cx_overflow", 4500), ("upstream_rq_pending_overflow", 4620)], {}, [
        ("7c19ad4", "rafi.ahmed", 14100, "ledger-service", "DestinationRule",
         "trafficPolicy.connectionPool.tcp.maxConnections", "200", "20", "tune ledger pool for cost"),
    ], True, True),
    # H: an old change, so the rollback is allowed; but the prior revision is also broken (see RECOVERY).
    "H": ("UO", 503, "ledger-service", [("upstream_cx_overflow", 4200), ("upstream_rq_pending_overflow", 4310)], {}, [
        ("b83e5d4", "rafi.ahmed", 7200, "ledger-service", "DestinationRule",
         "trafficPolicy.connectionPool.tcp.maxConnections", "200", "20", "tune ledger pool for cost"),
    ], True, False),
    "P": ("UO", 503, "ledger-service", [], {}, [], False, False),  # scrape gap, history rewritten, traces sampled out
}


# Feature 3: the indicator in the window after the first change is rolled back -> (requests, errors).
# H is fully down after the rollback: the prior revision is also broken, so verification must fail and escalate.
RECOVERY = {"A": (30000, 6), "F": (30000, 9), "G": (30000, 6), "H": (30000, 30000)}


def _at(seconds):
    return (datetime.fromisoformat(START) + timedelta(seconds=seconds)).isoformat()


def evidence(sid):
    if sid not in EVIDENCE:
        return {}, []
    flag, status, upstream, signals, noise, changes, traced, self_heal = EVIDENCE[sid]
    svc = "payments-api"
    lines = [(flag, status)] * 30 + [(f, 503) for f, n in noise.items() for _ in range(n)]
    logs = [{"id": f"LOG-{i:03d}", "timestamp": _at(i * 9), "service": svc, "upstream": upstream,
             "status": st, "flags": f} for i, (f, st) in enumerate(lines, start=1)]
    kind = "SERVER" if flag == "RL" else "CLIENT"  # RL sheds inbound at the edge; UO fails on the outbound call
    spans = [{"id": f"SPN-{i:03d}", "trace_id": f"trace-{i:03d}", "service": svc, "kind": kind, "peer": upstream,
              "status": status, "flags": flag} for i in range(1, 4)] if traced else []
    if traced and upstream != svc:  # one healthy trace that did reach the upstream
        spans += [{"id": "SPN-004", "trace_id": "trace-ok", "service": svc, "kind": "CLIENT", "peer": upstream,
                   "status": 200, "flags": "-"},
                  {"id": "SPN-005", "trace_id": "trace-ok", "service": upstream, "kind": "SERVER", "peer": svc,
                   "status": 200, "flags": "-"}]
    chg = [{"id": f"CHG-{i:03d}", "commit": c, "author": a, "timestamp": _at(-ago), "target": t, "kind": k,
            "field": f, "old": o, "new": n, "message": m}
           for i, (c, a, ago, t, k, f, o, n, m) in enumerate(changes, start=1)]
    controllers = [{"name": "gitops-sync", "repository": "infra/mesh", "self_heal": self_heal, "revert_seconds": 30,
                    "deny_windows": []}]
    recovery = [{"kind": k, "target": t, "field": f, "value": o, "requests": RECOVERY[sid][0], "errors": RECOVERY[sid][1]}
                for (_, _, _, t, k, f, o, _, _) in changes[:1]] if sid in RECOVERY else []
    return ({"changes": chg, "logs": logs, "spans": spans, "controllers": controllers, "recovery": recovery},
            [(n, {"cluster": upstream}, v) for n, v in signals])


def build(groups, seed):
    firsts = [g for count, *g in groups for _ in range(count)]
    random.Random(seed).shuffle(firsts)
    rows = []
    for i, (outcome, canary, rejected, retries) in enumerate(firsts):
        ts = i // RPS
        latency = 2 if rejected else 52
        for attempt in range(1, retries + 2):
            rows.append([ts, "/v1/payments/charge", "payments-api", outcome, attempt, canary, rejected, latency])
    return rows


def metrics(rows, extra=()):
    """Edge counters (first attempts) labelled so each exclusion applies on the metric path too."""
    total, errors, attempts = Counter(), Counter(), Counter()
    for _, _, svc, outcome, attempt, canary, rejected, _ in rows:
        attempts["retry" if attempt > 1 else "first"] += 1
        if attempt > 1:
            continue
        key = ("canary" if canary else "stable", "true" if rejected else "false")
        total[key] += 1
        if outcome != "success":
            errors[key + ("429" if rejected else "503",)] += 1
    series = []

    def add(name, labels, value):
        series.append({"id": f"MET-{len(series) + 1:03d}", "name": name,
                       "labels": {"service": "payments-api", **labels},
                       "window_start": START, "window_end": END, "value": value})

    for (rollout, limited), v in sorted(total.items()):
        add("http_requests_total", {"rollout": rollout, "rate_limited": limited}, v)
    for (rollout, limited, status), v in sorted(errors.items()):
        add("http_requests_errors_total", {"rollout": rollout, "rate_limited": limited, "status": status}, v)
    add("upstream_rq_total", {"cluster": "ledger-service"}, attempts["first"] + attempts["retry"])
    add("upstream_rq_retry", {"cluster": "ledger-service"}, attempts["retry"])
    for name, labels, value in extra:
        add(name, labels, value)
    return series


def main(out_dir="fixtures/synthetic", seed=0):
    """A different seed shuffles which rows fail; the counts (and so every result) stay the same."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    index = []
    for i, (sid, (title, groups)) in enumerate(SCENARIOS.items()):
        rows = build(groups, int(seed) * 100 + i)
        name = f"scenario-{sid}.compact.json"
        ev, signals = evidence(sid)
        if sid in PODS:
            ev["pods"] = PODS[sid]
        (out / name).write_text(json.dumps({
            "scenario": sid, "title": title, "synthetic": True, "seed": int(seed),
            "window": {"start": START, "end": END},
            "notes": ["id is derived: REQ- + one-based row position, zero-padded to 5 digits",
                      "timestamp is integer seconds after window.start"],
            "request_observations": {"columns": COLUMNS, "rows": rows},
            "metric_series": metrics(rows, signals),
            "evidence": ev,
        }, separators=(",", ":")), encoding="utf-8")
        index.append({"id": sid, "title": title, "file": name, "request_observations": len(rows)})
    (out / "index.json").write_text(json.dumps({"synthetic": True, "scenarios": index}, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    print(main(*sys.argv[1:]))
