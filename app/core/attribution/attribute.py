"""Feature 2: exact causal chain proof (R2, R10).

change -> field -> Envoy flag -> signal metric -> trace span, every link citing evidence ids, or
"insufficient evidence: missing <X>" at the first link that has none. Rules only, no LLM.
Names match exactly (never fx-rates-service for fx-rates-cache). Changes are ranked by mechanism, not recency.
"""
from collections import Counter
from datetime import datetime, timedelta, timezone

from app.core.model import CausalChain, Change, Link, LogLine, MetricSample, RuledOut, Span
from app.core.slo.compute import Evaluation

# response flag -> (failure mode, signal metrics: distinguishing first, then leading indicators,
#                   config field names that can produce it)
MECHANISMS = {
    "UO": ("upstream connection pool overflow", ("upstream_cx_overflow", "upstream_rq_pending_overflow"),
           {"maxConnections", "http1MaxPendingRequests", "http2MaxRequests", "maxRequestsPerConnection"}),
    "UH": ("no healthy upstream host (outlier ejection)", ("upstream_cx_none_healthy",), {"outlierDetection"}),
    "UT": ("upstream request timeout", ("upstream_rq_timeout",), {"timeout"}),
    "URX": ("retry limit exceeded", ("upstream_rq_retry_limit_exceeded",), {"retries", "attempts"}),
    "RL": ("rate-limit shed", ("http_local_rate_limit_rate_limited",), {"local_rate_limit", "max_tokens", "tokens_per_fill"}),
}
GENUINE = "-"  # no Envoy flag: the proxy passed on the upstream's own 503
FAILING = {503, 504, 429}  # 504 = upstream timeout (UT)
BST = timezone(timedelta(hours=6), "BST")
CITE = 5  # ids cited per link; the claim carries the full count
ORDER = ("change", "field", "flag", "signal", "span")  # README order; links are found failure-first


def attribute(service: str, logs: list[LogLine], metrics: list[MetricSample], spans: list[Span],
              changes: list[Change]) -> CausalChain:
    failing = [x for x in logs if x.service == service and x.status in FAILING]
    counts = dict(Counter(x.flags for x in failing).most_common())
    found: list[Link] = []
    mode = upstream = None
    ruled: list[RuledOut] = []

    def result(confidence, missing, explanation, cause=None):
        return CausalChain(service, confidence, tuple(sorted(found, key=lambda x: ORDER.index(x.step))), missing,
                           mode, upstream, counts, tuple(ruled), explanation, cause)

    def stop(missing):
        return result("insufficient", missing, f"insufficient evidence: missing {missing}")

    if not failing:
        return stop(f"proxy log lines with 503/429 for {service}")
    flag = next(iter(counts))
    if flag != GENUINE and flag not in MECHANISMS:
        return stop(f"a known mechanism for Envoy flag {flag!r}")
    group = [x for x in failing if x.flags == flag]
    upstream = Counter(x.upstream for x in group).most_common(1)[0][0]
    group = [x for x in group if x.upstream == upstream]
    onset = min(x.timestamp for x in group)
    status = group[0].status

    if flag == GENUINE:  # 503 at both reporters: the upstream failed, no mesh limit of ours rejected the call
        mode = "genuine upstream error"
        found.append(Link("flag", f"{len(group)} of {len(failing)} 503/429 log lines for {service} carry no Envoy "
                                  f"flag: the proxy passed on {upstream}'s own 503", tuple(x.id for x in group[:CITE])))
        own = [s for s in spans if s.service == upstream and s.kind == "SERVER" and s.status == 503]
        if not own:
            return stop(f"a {upstream} SERVER span returning 503 (to confirm {upstream} failed on its own)")
        found.append(Link("span", f"{len(own)} {upstream} SERVER span(s) returned 503 themselves",
                          tuple(s.id for s in own[:CITE])))
        return stop(f"a mesh config change that explains it: {upstream} returned 503 on its own (genuine upstream "
                    f"error), so no mesh field is to blame; {upstream} owners must review")

    mode, names, causes = MECHANISMS[flag]
    found.append(Link("flag", f"{len(group)} of {len(failing)} 503/429 log lines for {service} carry Envoy flag "
                              f"{flag} ({mode}) toward {upstream}", tuple(x.id for x in group[:CITE])))
    # Alternatives the flags rule out, so a supported cause always names at least one (R2, ATTRIBUTED).
    ruled.append(RuledOut(group[0].id, f"genuine upstream error: the {status}s carry flag {flag}, set by "
                                       f"{service}'s own proxy, so {upstream} did not fail on its own"))
    for other, n in counts.items():
        if other != flag:
            alt = MECHANISMS[other][0] if other in MECHANISMS else "genuine upstream error" if other == GENUINE else other
            first = next(x for x in failing if x.flags == other)
            ruled.append(RuledOut(first.id, f"{alt} ({other}): only {n} of {len(failing)} failing log lines, "
                                            f"not the main failure"))

    # Check every remaining link, so a blind spot lists everything that is missing, not only the first gap.
    missing = []
    signal = {n: [m for m in metrics if m.name == n and m.labels.get("cluster") == upstream and m.value > 0]
              for n in names}
    seen = [n for n in names if signal[n]]
    if seen:
        roles = {names[0]: "distinguishing metric"} | {n: "leading indicator" for n in names[1:]}
        found.append(Link("signal", "; ".join(f"{n}{{cluster={upstream}}} = {sum(m.value for m in signal[n]):g} "
                                              f"({roles[n]})" for n in seen),
                          tuple(m.id for n in seen for m in signal[n])))
    else:
        missing.append(f"metric {' or '.join(names)}{{cluster={upstream}}}")

    proof = [s for s in spans if s.service == service and s.flags == flag and s.status in FAILING and s.peer == upstream]
    if flag == "UO":  # pool overflow happens before the request leaves: the upstream must have no SERVER span
        reached = {s.trace_id for s in spans if s.service == upstream and s.kind == "SERVER"}
        proof = [s for s in proof if s.trace_id not in reached]
    if not proof:
        missing.append(f"a trace span on {service} failing with flag {flag}"
                       + (f" and no {upstream} SERVER span" if flag == "UO" else ""))
    else:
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
        missing.append(f"a config change to {upstream} touching {' / '.join(sorted(causes))} before {_t(onset)}")
    if missing:
        return stop("; ".join(missing))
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
                  f"{service} requests to {upstream} failed with {status} {flag} ({mode}); {seen[0]} confirms it "
                  f"and traces show the failing spans."
                  + f" Ruled out: {'; '.join(r.reason for r in ruled)}.", cause=c)


def no_incident(ev: Evaluation) -> str | None:
    """R2 attributes only "when an indicator crosses its threshold": a short window above its tier threshold
    (paging, or burning hard before the long window confirms). Otherwise say why there is nothing to attribute."""
    if any(t.fires or t.short_burn > t.threshold for t in ev.tiers):
        return None
    why = f"users see {ev.error_rate:.2%} errors (burn {ev.burn_rate:.1f}×), below every page threshold"
    top = max(ev.exclusions, key=lambda e: e.removed, default=None)
    if top and top.removed:
        why += (f"; the dashboard spike is {top.reason}: {top.removed:,} requests, without this rule "
                f"{top.error_rate_without_rule:.2%}. Not a {ev.service} fault")
    return why


def unknown_evidence(chain: CausalChain, known_ids: set[str]) -> list[str]:
    """Guardrail for any producer of a chain (rules now, LLM later): every cited id must exist."""
    cited = [i for link in chain.links for i in link.evidence] + [r.id for r in chain.ruled_out]
    return [i for i in cited if i not in known_ids]


def _t(ts: datetime) -> str:
    return ts.astimezone(BST).strftime("%H:%M:%S BST")  # stored in UTC, shown in Bangladesh time
