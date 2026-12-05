"""Feature 8 (R3): blast radius and severity. Pure Python: imports only app.core.

Severity comes from user-visible impact, never from how many errors were reported:
- SEV-1: the user-visible burn crosses the page tier threshold (the threshold is shown)
- UNATTRIBUTED: it pages, but the evidence does not support a cause
- SEV-2: degradation confined to a subset: an unready pod, the canary
- SEV-3: no measured user-visible impact
The radius is only what failed: a route, a pod, the canary. It is never widened to a namespace or a team.
Retried attempts show up in the internal rate and the amplification factor; the budget sees first attempts only.
"""
from collections import Counter
from dataclasses import dataclass

from app.core.slo.compute import Evaluation, _kept


@dataclass(frozen=True)
class Blast:
    severity: str
    reason: str
    scope: str  # service | pod | canary | none
    radius: tuple[str, ...]  # what is affected, by name
    page_threshold: float
    page_burn: dict  # long and short window burn of the page tier
    routes: tuple[dict, ...]  # user-visible requests and error rate per service and route
    canary: dict
    pods: dict
    retries: dict  # internal vs user-visible rate, amplification factor and its counters


def _rate(bad, total):
    return bad / total if total else 0.0


def assess(ev: Evaluation, requests, exclusions, metrics, pods: list[dict], chain) -> Blast:
    """chain: the causal chain, or None when nothing crossed a threshold."""
    kept = _kept(requests, exclusions)
    total, bad = Counter((r.service, r.route) for r in kept), Counter((r.service, r.route) for r in kept if not r.good)
    routes = tuple({"service": s, "route": ro, "requests": n, "errors": bad[(s, ro)], "error_rate": _rate(bad[(s, ro)], n)}
                   for (s, ro), n in sorted(total.items()))

    first_canary = [r for r in requests if r.is_canary and r.attempt_number == 1]
    canary = {"requests": len(first_canary), "errors": sum(not r.good for r in first_canary)}
    canary["error_rate"] = _rate(canary["errors"], canary["requests"])

    # every attempt the mesh sent in the user-visible scope, retries included
    attempts = [r for r in requests if not r.is_canary and not r.mesh_rejected]
    failed = sum(not r.good for r in attempts)
    internal = _rate(failed, len(attempts))
    counter = {n: sum(m.value for m in metrics if m.name == n) for n in ("upstream_rq_total", "upstream_rq_retry")}
    rq_total, rq_retry = counter["upstream_rq_total"], counter["upstream_rq_retry"]
    retries = {"internal_error_rate": internal, "user_error_rate": ev.error_rate,
               "attempts": len(attempts), "failed_attempts": failed, "failed_requests": ev.bad,
               "amplification_factor": round(internal / ev.error_rate, 2) if ev.error_rate else None,
               "attempts_per_failed_request": round(failed / ev.bad, 2) if ev.bad else None,
               "upstream_rq_total": rq_total, "upstream_rq_retry": rq_retry,
               "load_amplification": round(rq_total / (rq_total - rq_retry), 3) if rq_total > rq_retry else None,
               "budget_charged_on": "user-visible first attempts only"}

    pods = [p for p in pods if p.get("service") == ev.service]  # another service's pods are not this blast radius
    unready = [p for p in pods if not p.get("ready")]
    pod_view = {"total": len(pods), "ready": len(pods) - len(unready), "unready": unready,
                "provided": bool(pods)}

    page = ev.tiers[0] if ev.tiers else None
    threshold = page.threshold if page else 0.0
    burn = {"tier": page.name, "long": page.long_burn, "short": page.short_burn,
            "long_coverage": page.long_coverage} if page else {}
    # A 5-minute fixture cannot fill the long window: the short window decides until it can (shown in the reason).
    paging = bool(page) and (page.fires or (page.short_burn > threshold and page.long_coverage < 1.0))
    failing = tuple(f"{r['service']} {r['route']}" for r in routes if r["errors"])

    if paging:
        how = (f"page tier {page.name} fired: long {page.long_burn:.1f}x and short {page.short_burn:.1f}x > {threshold:g}x"
               if page.fires else
               f"short window {page.short_burn:.1f}x > page threshold {threshold:g}x; the long window holds only "
               f"{page.long_coverage:.0%} of its data, so it cannot confirm yet")
        if chain is None or chain.confidence != "supported":
            return Blast("UNATTRIBUTED", f"users are failing ({how}), but the evidence does not support a cause",
                         "service", failing, threshold, burn, routes, canary, pod_view, retries)
        radius = failing + ((f"upstream {chain.upstream}",) if chain.upstream else ())
        return Blast("SEV-1", f"user-visible failures burn the budget: {how}", "service", radius,
                     threshold, burn, routes, canary, pod_view, retries)
    if unready:
        names = ", ".join(f"{p['name']} ({p.get('status', 'not ready')})" for p in unready)
        return Blast("SEV-2", f"confined to {len(unready)} of {len(pods)} pods: {names}; the other "
                     f"{len(pods) - len(unready)} are ready, so the service itself is not the cause",
                     "pod", tuple(p["name"] for p in unready), threshold, burn, routes, canary, pod_view, retries)
    if canary["errors"]:
        return Blast("SEV-2", f"confined to the canary: {canary['errors']} of {canary['requests']} canary requests "
                     f"failed ({canary['error_rate']:.1%}); users see {ev.error_rate:.2%}, below the page threshold",
                     "canary", ("canary subset",), threshold, burn, routes, canary, pod_view, retries)
    return Blast("SEV-3", f"no measured user-visible impact: users see {ev.error_rate:.2%} "
                 f"(burn {ev.burn_rate:.1f}x), below the page threshold {threshold:g}x",
                 "none", (), threshold, burn, routes, canary, pod_view, retries)
