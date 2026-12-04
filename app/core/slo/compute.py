"""R1 Observe: user-visible SLI with auditable exclusions, error budget, multi-window burn ladder."""
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.model import MetricSample, Request, SloPolicy

# Strategy table: config names a rule, the rule explains itself.
# (request predicate, reason, metric-label predicate)
EXCLUSIONS = {
    "canary": (lambda r: r.is_canary, "active canary route (is_canary)",
               lambda lb: lb.get("rollout") == "canary"),
    "rate_limited": (lambda r: r.mesh_rejected, "shed by the mesh local rate limiter (mesh_rejected / 429)",
                     lambda lb: lb.get("rate_limited") == "true" or lb.get("status") == "429"),
    # Edge http_requests_* counters count first attempts only, so nothing to remove on the metric path.
    "retry_attempt": (lambda r: r.attempt_number > 1, "retry of a request already counted (attempt_number > 1)",
                      lambda lb: False),
}


@dataclass(frozen=True)
class ExclusionReport:
    rule: str
    reason: str
    removed: int
    error_rate_without_rule: float  # what the SLI would say if only this rule were dropped


@dataclass(frozen=True)
class TierResult:
    name: str
    threshold: float
    long_burn: float
    short_burn: float
    long_coverage: float  # fraction of the long window actually covered by data
    fires: bool


@dataclass(frozen=True)
class Evaluation:
    service: str
    objective: float
    total: int
    bad: int
    error_rate: float
    error_rate_unfiltered: float  # no exclusions: what a naive dashboard would show
    sli: float
    burn_rate: float  # single window over all data, shown beside the ladder
    budget_consumed: float  # fraction of the window_days budget
    budget_remaining: float
    exclusions: tuple[ExclusionReport, ...]
    tiers: tuple[TierResult, ...]
    pages: bool


@dataclass(frozen=True)
class MetricEvaluation:
    total: float
    bad: float
    error_rate: float
    burn_rate: float
    error_rate_unfiltered: float  # what the dashboard shows
    error_rate_without_rule: dict  # rule -> error rate if only that rule were dropped
    evidence: tuple[str, ...]  # metric series ids used


def _rules(names, kind=0):
    unknown = [n for n in names if n not in EXCLUSIONS]
    if unknown:
        raise ValueError(f"unknown exclusion rule(s): {unknown}")
    return [EXCLUSIONS[n][kind] for n in names]


def evaluate_metrics(series: list[MetricSample], policy: SloPolicy) -> MetricEvaluation:
    """Second, independent path to the SLI: edge counters with the same exclusions applied by label."""
    def rate(names):
        rules = _rules(names, kind=2)
        def total(metric):
            return sum(s.value for s in series if s.name == metric and not any(r(s.labels) for r in rules))
        t, b = total("http_requests_total"), total("http_requests_errors_total")
        return t, b, (b / t if t else 0.0)

    t, b, r = rate(policy.exclusions)
    return MetricEvaluation(
        total=t, bad=b, error_rate=r, burn_rate=burn_rate(r, policy.objective),
        error_rate_unfiltered=rate([])[2],
        error_rate_without_rule={n: rate([o for o in policy.exclusions if o != n])[2] for n in policy.exclusions},
        evidence=tuple(s.id for s in series if s.name in ("http_requests_total", "http_requests_errors_total")),
    )


def _kept(requests, names):
    rules = _rules(names)
    return [r for r in requests if not any(rule(r) for rule in rules)]


def _error_rate(requests) -> float:
    return sum(not r.good for r in requests) / len(requests) if requests else 0.0


def burn_rate(error_rate: float, objective: float) -> float:
    return error_rate / (1 - objective)


def _window_burn(kept, start, end, seconds, policy):
    """Burn over [end - seconds, end). Returns (burn, coverage)."""
    w_start = end - timedelta(seconds=seconds)
    in_w = [r for r in kept if w_start <= r.timestamp < end]
    covered = (end - max(w_start, start)).total_seconds()
    coverage = min(1.0, covered / seconds)
    bad = sum(not r.good for r in in_w)
    total = len(in_w)
    if policy.assume_clean_history and coverage < 1.0:
        total = total / coverage  # missing history assumed clean at the observed request rate
    return burn_rate(bad / total if total else 0.0, policy.objective), coverage


def evaluate(requests: list[Request], policy: SloPolicy, start: datetime, end: datetime) -> Evaluation:
    kept = _kept(requests, policy.exclusions)
    bad = sum(not r.good for r in kept)
    rate = _error_rate(kept)

    reports = tuple(
        ExclusionReport(
            rule=name,
            reason=EXCLUSIONS[name][1],
            removed=sum(EXCLUSIONS[name][0](r) for r in requests),
            error_rate_without_rule=_error_rate(_kept(requests, [n for n in policy.exclusions if n != name])),
        )
        for name in policy.exclusions
    )

    tiers = []
    for t in policy.tiers:
        long_burn, coverage = _window_burn(kept, start, end, t.long_seconds, policy)
        short_burn, _ = _window_burn(kept, start, end, t.short_seconds, policy)
        tiers.append(TierResult(t.name, t.threshold, long_burn, short_burn, coverage,
                                long_burn > t.threshold and short_burn > t.threshold))

    # shortcut: budget assumes the observed request rate holds for window_days; use stored totals once 72h data exists (R8).
    data_seconds = (end - start).total_seconds()
    expected = len(kept) / data_seconds * policy.window_days * 86400 if data_seconds else 0
    allowed = (1 - policy.objective) * expected
    consumed = bad / allowed if allowed else 0.0

    return Evaluation(
        service=policy.service, objective=policy.objective, total=len(kept), bad=bad,
        error_rate=rate, error_rate_unfiltered=_error_rate(requests), sli=1 - rate, burn_rate=burn_rate(rate, policy.objective),
        budget_consumed=consumed, budget_remaining=max(0.0, 1 - consumed),
        exclusions=reports, tiers=tuple(tiers), pages=any(t.fires for t in tiers),
    )
