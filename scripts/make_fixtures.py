"""Synthetic stand-in for the organisers' fixtures, scenarios A-D (feature 1).

Writes fixtures/synthetic/scenario-X.compact.json in the Appendix A.2 compact format, using the
counts from docs/problem-statement.md Appendix A.3-A.5 (Part I reading). Metric series are derived
from the same rows, so the request path and the metric path must agree.
shortcut: logs, traces and config revisions are not generated yet; add them for feature 2, or
replace this folder with the official fixtures/ when the organisers' files are available.

Usage: python -m scripts.make_fixtures [out_dir] [seed]
"""
import json
import random
import sys
from collections import Counter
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
}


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


def metrics(rows):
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
    return series


def main(out_dir="fixtures/synthetic", seed=0):
    """A different seed shuffles which rows fail; the counts (and so every result) stay the same."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    index = []
    for i, (sid, (title, groups)) in enumerate(SCENARIOS.items()):
        rows = build(groups, int(seed) * 100 + i)
        name = f"scenario-{sid}.compact.json"
        (out / name).write_text(json.dumps({
            "scenario": sid, "title": title, "synthetic": True, "seed": int(seed),
            "window": {"start": START, "end": END},
            "notes": ["id is derived: REQ- + one-based row position, zero-padded to 5 digits",
                      "timestamp is integer seconds after window.start"],
            "request_observations": {"columns": COLUMNS, "rows": rows},
            "metric_series": metrics(rows),
        }, separators=(",", ":")), encoding="utf-8")
        index.append({"id": sid, "title": title, "file": name, "request_observations": len(rows)})
    (out / "index.json").write_text(json.dumps({"synthetic": True, "scenarios": index}, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    print(main(*sys.argv[1:]))
