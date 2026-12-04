"""Feature 2: exact causal chain proof (R2, R10).

change -> field -> Envoy flag -> signal metric -> trace span, every link citing evidence ids, or
"insufficient evidence: missing <X>" at the first link that has none. Rules only, no LLM.
Names match exactly (never fx-rates-service for fx-rates-cache). Changes are ranked by mechanism, not recency.
"""
from collections import Counter
from datetime import datetime

from core.model import CausalChain, Change, Link, LogLine, MetricSample, RuledOut, Span

# response flag -> (failure mode, signal metric, config field names that can produce it)
MECHANISMS = {
    "UO": ("upstream connection pool overflow", "upstream_rq_pending_overflow",
           {"maxConnections", "http1MaxPendingRequests", "http2MaxRequests", "maxRequestsPerConnection"}),
    "UH": ("no healthy upstream host (outlier ejection)", "upstream_cx_none_healthy", {"outlierDetection"}),
    "UT": ("upstream request timeout", "upstream_rq_timeout", {"timeout"}),
    "URX": ("retry limit exceeded", "upstream_rq_retry_limit_exceeded", {"retries", "attempts"}),
    "RL": ("rate-limit shed", "http_local_rate_limit_rate_limited", {"local_rate_limit", "max_tokens", "tokens_per_fill"}),
}
FAILING = {503, 429}
CITE = 5  # ids cited per link; the claim carries the full count
ORDER = ("change", "field", "flag", "signal", "span")  # README order; links are found failure-first


def attribute(service: str, logs: list[LogLine], metrics: list[MetricSample], spans: list[Span],
              changes: list[Change]) -> CausalChain:
    failing = [x for x in logs if x.service == service and x.status in FAILING]
    counts = dict(Counter(x.flags for x in failing).most_common())
    found: list[Link] = []
    mode = upstream = None
    ruled: list[RuledOut] = []

    def result(confidence, missing, explanation):
        return CausalChain(service, confidence, tuple(sorted(found, key=lambda x: ORDER.index(x.step))), missing,
                           mode, upstream, counts, tuple(ruled), explanation)

    def stop(missing):
        return result("insufficient", missing, f"insufficient evidence: missing {missing}")

    if not failing:
        return stop(f"proxy log lines with 503/429 for {service}")
    flag = next(iter(counts))
    if flag not in MECHANISMS:
        return stop(f"a known mechanism for Envoy flag {flag!r}")
    mode, metric, causes = MECHANISMS[flag]
    group = [x for x in failing if x.flags == flag]
    upstream = Counter(x.upstream for x in group).most_common(1)[0][0]
    group = [x for x in group if x.upstream == upstream]
    onset = min(x.timestamp for x in group)
    status = group[0].status
    found.append(Link("flag", f"{len(group)} of {len(failing)} 503/429 log lines for {service} carry Envoy flag "
                              f"{flag} ({mode}) toward {upstream}", tuple(x.id for x in group[:CITE])))

    signal = [m for m in metrics if m.name == metric and m.labels.get("cluster") == upstream and m.value > 0]
    if not signal:
        return stop(f"metric {metric}{{cluster={upstream}}}")
    found.append(Link("signal", f"{metric}{{cluster={upstream}}} = {sum(m.value for m in signal):g}",
                      tuple(m.id for m in signal)))

    proof = [s for s in spans if s.service == service and s.flags == flag and s.status in FAILING and s.peer == upstream]
    if flag == "UO":  # pool overflow happens before the request leaves: the upstream must have no SERVER span
        reached = {s.trace_id for s in spans if s.service == upstream and s.kind == "SERVER"}
        proof = [s for s in proof if s.trace_id not in reached]
    if not proof:
        return stop(f"a trace span on {service} failing with flag {flag}"
                    + (f" and no {upstream} SERVER span" if flag == "UO" else ""))
    found.append(Link("span", f"{len(proof)} {service} {proof[0].kind} span(s) fail with {proof[0].status} {flag}"
                              + (f"; {upstream} never received the request" if flag == "UO" else ""),
                      tuple(s.id for s in proof[:CITE])))

    candidates = []
    for c in sorted(changes, key=lambda c: c.timestamp):
        if c.target != upstream:
            ruled.append(RuledOut(c.id, f"commit {c.commit} targets {c.target}; the failing upstream is {upstream} "
                                        f"(names must match exactly)"))
        elif not set(c.field.split(".")) & causes:
            ruled.append(RuledOut(c.id, f"commit {c.commit} changes {c.field}, which cannot produce flag {flag}"))
        elif c.timestamp > onset:
            ruled.append(RuledOut(c.id, f"commit {c.commit} was made after the failure started"))
        else:
            candidates.append(c)
    if not candidates:
        return stop(f"a config change to {upstream} touching {' / '.join(sorted(causes))} before {_t(onset)}")
    if len(candidates) > 1:
        found.append(Link("change", f"{len(candidates)} changes fit the mechanism: commits "
                                    f"{', '.join(c.commit for c in candidates)}; a human must pick one",
                          tuple(c.id for c in candidates)))
        return result("correlated", None, f"Requests to {upstream} fail with {status} {flag} ({mode}), but "
                                          f"{len(candidates)} changes could explain it. Not enough evidence to choose.")
    c = candidates[0]
    found.append(Link("field", f"{c.field}: {c.old} → {c.new} on {c.kind}/{c.target}", (c.id,)))
    found.append(Link("change", f"commit {c.commit} by {c.author} at {_t(c.timestamp)}", (c.id,)))
    return result("supported", None,
                  f"Commit {c.commit} changed {c.field} on {upstream} from {c.old} to {c.new}. From {_t(onset)}, "
                  f"{service} requests to {upstream} failed with {status} {flag} ({mode}); {metric} confirms it "
                  f"and traces show the failing spans."
                  + (f" Ruled out: {'; '.join(r.reason for r in ruled)}." if ruled else ""))


def unknown_evidence(chain: CausalChain, known_ids: set[str]) -> list[str]:
    """Guardrail for any producer of a chain (rules now, LLM later): every cited id must exist."""
    return [i for link in chain.links for i in link.evidence if i not in known_ids]


def _t(ts: datetime) -> str:
    return ts.strftime("%H:%M:%S UTC")
