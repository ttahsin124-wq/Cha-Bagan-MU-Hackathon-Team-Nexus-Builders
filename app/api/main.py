"""FastAPI driving adapter: feature 1 "Is it really burning?" (R1), feature 2 "What broke?" (R2),
feature 3 "Is it safe to act?" (R4 plan + safety chain, R5 idempotent execution, R6 verify and close),
feature 11 the bounded agent (R15, R16) with its autonomy level and kill switch."""
import json
import os
import re
import sqlite3
import threading
import time
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from app.adapters.clock import make_clock
from app.adapters.config import load_env_file, load_policy, load_safety
from app.adapters.reasoning import make_reasoner
from app.adapters.remediation.sim_cluster import SimCluster
from app.adapters.telemetry.fixture import parse_fixture
from app.adapters.telemetry.generate import incident_fixture
from app.adapters.store.sqlite import SqliteStore
from app.core.lifecycle import TRANSITIONS, InvalidTransition, fold, require, verify
from app.core.agent.loop import LEVELS, RulesPlanner, run_agent
from app.core.blast.radius import assess
from app.core.attribution.attribute import FAILING, attribute, no_incident, unknown_evidence
from app.core.attribution.guard import bundle, check_proposal, reconcile, suspected_injection
from app.core.safety.chain import check, propose_plan
from app.core.slo.compute import EXCLUSIONS, evaluate, evaluate_metrics
from app.core.model import Change, LogLine, MetricSample, Span
from app.core.ports import (ActionStore, AuditStore, Clock, EvidenceStore, ObservationStore, Reasoner, ReasoningError,
                            Remediation)

WEB = Path(__file__).resolve().parents[2] / "web" / "index.html"
RUNNER = WEB.with_name("run.html")
AGENT = "agent"  # the actor on everything the agent records; never an approver


class ApiError(Exception):
    def __init__(self, status: int, error: str, message: str, detail: str):
        self.status, self.body = status, {"error": error, "message": message, "detail": detail}


# --- user-supplied evidence for POST /reasoning/try (the shape GET /scenarios/{id}/reasoning-input returns) ---
class LogIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=100)
    time: datetime
    upstream: str = Field(..., min_length=1, max_length=200)
    status: int
    flags: str = Field(..., max_length=20)


class MetricIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=100)
    name: str = Field(..., min_length=1, max_length=200)
    labels: dict[str, str] = {}
    value: float


class SpanIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=100)
    trace_id: str = Field(..., max_length=100)
    service: str = Field(..., max_length=200)
    kind: str = Field(..., max_length=20)
    peer: str = Field(..., max_length=200)
    status: int
    flags: str = Field(..., max_length=20)


class ChangeIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=100)
    commit: str = Field(..., min_length=1, max_length=64)
    author: str = Field(..., max_length=200)
    time: datetime
    kind: str = Field(..., max_length=100)
    target: str = Field(..., min_length=1, max_length=200)
    field: str = Field(..., min_length=1, max_length=300)
    old: str = Field(..., max_length=200)
    new: str = Field(..., max_length=200)
    message: str = Field("", max_length=2000)  # untrusted text: wrapped for the model, never followed


class TryRequest(BaseModel):
    """Limits keep one request's model cost bounded."""
    service: str = Field(..., min_length=1, max_length=200)
    failing_logs: list[LogIn] = Field(..., max_length=200)
    metrics: list[MetricIn] = Field([], max_length=100)
    spans: list[SpanIn] = Field([], max_length=100)
    changes: list[ChangeIn] = Field([], max_length=50)


def _utc(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)  # a time without a zone is read as UTC


# --- a new incident from the console form (POST /scenarios/generate) -----------------------------------------
class ChangeForm(BaseModel):
    commit: str = Field(..., pattern=r"^[0-9a-f]{4,40}$")
    author: str = Field(..., min_length=1, max_length=100)
    minutes_ago: int = Field(..., ge=0, le=60 * 24 * 30)  # before the end of the window, when the decision is taken
    kind: str = Field("DestinationRule", min_length=1, max_length=100)
    target: str = Field(..., min_length=1, max_length=200)
    field: str = Field(..., min_length=1, max_length=300)
    old: str = Field(..., max_length=200)
    new: str = Field(..., max_length=200)
    message: str = Field("", max_length=2000)  # untrusted text


class IncidentForm(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
    total: int = Field(30000, ge=100, le=100_000)  # first-attempt requests in the 5-minute window
    errors: int = Field(0, ge=0)  # user-visible failures
    canary_errors: int = Field(0, ge=0)
    rate_limited: int = Field(0, ge=0)  # shed by the mesh's local rate limit (429)
    retried_errors: int = Field(0, ge=0)  # failures that were retried twice
    flag: str = Field("UO", pattern=r"^(UO|UH|UT|URX|RL|-)$")
    status: int = Field(503, ge=400, le=599)
    upstream: str = Field("ledger-service", min_length=1, max_length=200)
    log_lines: int = Field(30, ge=0, le=200)
    signal_value: int = Field(0, ge=0)  # 0 = the failure mode's metric is missing (a blind spot)
    traced: bool = True
    self_heal: bool = False
    recovery_errors: int = Field(0, ge=0)  # errors in the window after rolling the first change back
    changes: list[ChangeForm] = Field([], max_length=20)


class EvaluationRequest(BaseModel):
    actor: str = Field("sre-demo", min_length=1)
    exclusions: list[str] | None = None  # None = use app/config/slo.yaml


class ApprovalRequest(BaseModel):
    actor: str = Field(..., min_length=1)  # a role, e.g. platform-demo
    action_id: str = Field(..., min_length=1)


class ActionRequest(BaseModel):
    actor: str = Field(..., min_length=1)
    action_id: str = Field(..., min_length=1)
    idempotency_key: str = Field(..., min_length=1, max_length=200)


class RejectRequest(BaseModel):
    actor: str = Field(..., min_length=1)
    action_id: str = Field(..., min_length=1)
    reason: str = Field(..., min_length=1, max_length=2000)


class GitFixRequest(BaseModel):
    actor: str = Field(..., min_length=1)
    action_id: str = Field(..., min_length=1)
    pull_request: str = Field("", max_length=300)  # link or id of the merged revert PR
    reason: str = Field("", max_length=2000)


class ReasonRequest(BaseModel):
    actor: str = Field(..., min_length=1)
    reason: str = Field("", max_length=2000)


class AutonomyRequest(BaseModel):
    actor: str = Field(..., min_length=1)
    level: str = Field(..., pattern=r"^L[0-3]$")
    reason: str = Field(..., min_length=1, max_length=500)


class AgentRequest(BaseModel):
    actor: str = Field(..., min_length=1)
    planner: str = Field("model", pattern=r"^(model|rules)$")  # model = the configured reasoner, if any


def create_app(db_path: str | None = None, config_path: str | None = None, safety_path: str | None = None,
               reasoner: Reasoner | None = None, worker_wait: float = 20.0) -> FastAPI:
    """worker_wait: seconds the agent's verify_recovery waits for the worker to apply a submitted fix."""
    store = SqliteStore(db_path or os.environ.get("DB_PATH", "data/ops.db"))
    observations: ObservationStore = store
    audit: AuditStore = store
    evidence: EvidenceStore = store
    actions: ActionStore = store
    cluster: Remediation = SimCluster(store)
    clock: Clock = make_clock(os.environ.get("CLOCK", "fixture"), store)
    reasoner = reasoner or make_reasoner()  # None = rules only (REASONING_ADAPTER=rules or no NVIDIA_API_KEY)
    answers = {}  # (scenario, service) -> (chain, reasoning): the model is asked once, not on every 2 s poll
    asking = threading.Lock()
    config = config_path or os.environ.get("SLO_CONFIG", "app/config/slo.yaml")
    safety_config = safety_path or os.environ.get("SAFETY_CONFIG", "app/config/safety.yaml")
    app = FastAPI(title="CHA-BAGAN OPS AI")

    @app.exception_handler(ApiError)
    def _api_error(_: Request, exc: ApiError):
        return JSONResponse(exc.body, status_code=exc.status)

    def compute(scenario: str, service: str, exclusions: list[str] | None = None) -> dict:
        """exclusions=None uses the config; a list is a view-only override (the config file is never changed)."""
        window = observations.window(scenario)
        if window is None:
            raise ApiError(404, "NOT_FOUND", f"unknown scenario: {scenario}", "GET /scenarios lists valid ids")
        try:
            policy = load_policy(service, config)  # read on every call: config edits recompute from stored data
        except KeyError:
            raise ApiError(404, "NOT_FOUND", f"unknown service: {service}", "services are listed in app/config/slo.yaml")
        except ValueError as e:
            raise ApiError(422, "CONFIG_INVALID", f"app/config/slo.yaml: {e}", "fix the value and the page recovers on its own")
        configured = policy.exclusions
        try:
            _ = [EXCLUSIONS[n] for n in configured]
        except KeyError as e:
            raise ApiError(422, "CONFIG_INVALID", f"app/config/slo.yaml: unknown exclusion rule {e}",
                           f"valid rules: {', '.join(EXCLUSIONS)}")
        if exclusions is not None:
            unknown = [n for n in exclusions if n not in EXCLUSIONS]
            if unknown:
                raise ApiError(422, "VALIDATION", f"unknown exclusion rule(s): {unknown}",
                               f"valid rules: {', '.join(EXCLUSIONS)}")
            policy = replace(policy, exclusions=tuple(dict.fromkeys(exclusions)))
        ev = evaluate(observations.requests(scenario), policy, *window)
        mv = evaluate_metrics(observations.metrics(scenario), policy)
        return {
            "scenario": scenario, "window": {"start": window[0].isoformat(), "end": window[1].isoformat()},
            "policy": asdict(policy), "request_path": asdict(ev),
            "metric_path": asdict(mv) if mv.total else None,
            "paths_agree": abs(ev.error_rate - mv.error_rate) < 1e-6 if mv.total else None,
            "available_exclusions": [{"rule": n, "reason": EXCLUSIONS[n][1], "applied": n in policy.exclusions}
                                     for n in EXCLUSIONS],
            "configured_exclusions": list(configured),
            "overridden": set(policy.exclusions) != set(configured),
            "no_incident": no_incident(ev),  # None = an indicator crossed its threshold, so attribute
        }

    def incident(scenario: str):
        return fold(audit.events(f"scenario-{scenario}"))

    def move(scenario: str, target: str):
        """409 INVALID_TRANSITION naming the current state; nothing is written."""
        inc = incident(scenario)
        try:
            require(inc.state, target)
        except InvalidTransition as e:
            hint = {"PLANNING": "record the attribution first (POST /scenarios/{id}/attributions)",
                    "ATTRIBUTING": "the cause is already recorded; reopen or reject the plan to attribute again"}
            raise ApiError(409, "INVALID_TRANSITION", f"incident is {e.current}; cannot move to {e.target}",
                           hint.get(e.target, "the incident keeps its current state; GET /scenarios/{id}/incident shows it"))
        return inc

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(WEB)

    @app.get("/run", include_in_schema=False)
    def runner():
        """The incident runner: send an incident and watch each stage decide, one at a time."""
        return FileResponse(RUNNER)

    @app.get("/health")
    def health():
        return {"status": "ok", "scenarios": len(store.scenarios())}

    @app.get("/scenarios")
    def scenarios():
        return store.scenarios()

    def add_scenario(data: dict) -> dict:
        """Every new incident enters here, whichever way it came. Never overwrites: ids and history stay unique."""
        sid = str(data.get("scenario", ""))
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", sid):
            raise ApiError(422, "VALIDATION", f"scenario id {sid!r} is invalid", "use 1-40 letters, digits, - or _")
        if observations.window(sid) is not None:
            raise ApiError(409, "SCENARIO_EXISTS", f"scenario {sid} already exists",
                           "choose another id; an existing incident and its history are never overwritten")
        rows = (data.get("request_observations") or {}).get("rows") or []
        if not 1 <= len(rows) <= 300_000:
            raise ApiError(422, "VALIDATION", f"{len(rows)} request rows", "a scenario needs 1 to 300,000 rows")
        try:
            fx = parse_fixture(data)
        except (KeyError, ValueError, TypeError, AttributeError) as e:
            raise ApiError(422, "VALIDATION", f"not a compact fixture document: {type(e).__name__}: {e}"[:300],
                           "the format is statement Appendix A.2: window, request_observations, metric_series, evidence")
        return {"scenario": sid, "title": fx.title, "records": store.ingest(fx)}

    @app.post("/scenarios", status_code=201)
    def upload_scenario(data: dict, later: BackgroundTasks):
        """A compact fixture document (statement Appendix A.2), e.g. an organiser's file, becomes a new scenario."""
        created = add_scenario(data)
        later.add_task(autorun, created["scenario"], "new incident")
        return created

    @app.post("/scenarios/generate", status_code=201)
    def generate_scenario(form: IncidentForm, later: BackgroundTasks):
        """A new incident from counts and changes: request rows, metrics, logs, spans and controller are derived."""
        failing = form.errors + form.canary_errors + form.rate_limited + form.retried_errors
        if failing > form.total:
            raise ApiError(422, "VALIDATION", f"{failing} failing requests is more than the total {form.total}",
                           "errors + canary_errors + rate_limited + retried_errors must not exceed total")
        taken = {s["id"] for s in store.scenarios()}
        sid = next(f"U{i}" for i in range(1, len(taken) + 2) if f"U{i}" not in taken)
        created = add_scenario(incident_fixture(sid, form.model_dump()))
        later.add_task(autorun, sid, "new incident")
        return created

    @app.get("/scenarios/{scenario}/slo")
    def slo(scenario: str, service: str = "payments-api", exclusions: str | None = None):
        """exclusions: comma-separated rule names to apply instead of the config; empty string = none."""
        chosen = None if exclusions is None else [n.strip() for n in exclusions.split(",") if n.strip()]
        return compute(scenario, service, chosen)

    @app.post("/scenarios/{scenario}/evaluations", status_code=201)
    def record(scenario: str, body: EvaluationRequest, service: str = "payments-api"):
        result = compute(scenario, service, body.exclusions)
        ev = result["request_path"]
        event = audit.append_event(f"scenario-{scenario}", "indicator_computed", body.actor, {
            "service": service, "objective": ev["objective"], "sli": ev["sli"], "burn_rate": ev["burn_rate"],
            "pages": ev["pages"], "excluded": {e["rule"]: e["removed"] for e in ev["exclusions"]},
            "overridden": result["overridden"],
            "budget_consumed": ev["budget_consumed"], "paths_agree": result["paths_agree"],
        })
        return {"event": event, "evaluation": result}

    def build_chain(scenario: str, service: str):
        slo = compute(scenario, service)  # same 404s as /slo for an unknown scenario or service; never guessed
        logs, spans, changes = evidence.logs(scenario), evidence.spans(scenario), evidence.changes(scenario)
        metrics = observations.metrics(scenario)
        chain, reasoning = attribute(service, logs, metrics, spans, changes), {
            "adapter": "rules", "used": "rules", "injection_suspected": suspected_injection(changes)}  # with or without a model
        if reasoner and not slo["no_incident"]:
            chain, reasoning = reason(scenario, service, logs, metrics, spans, changes, chain)
        records = {x.id: {"type": t, **asdict(x)} for t, items in
                   (("log", logs), ("span", spans), ("change", changes), ("metric", metrics)) for x in items}
        assert not unknown_evidence(chain, set(records)), "chain cites evidence that does not exist"
        return slo, chain, records, reasoning

    def reason(scenario, service, logs, metrics, spans, changes, rules):
        """The model proposes, the guardrails check, the rules must agree. A failed call is not cached, so the
        circuit breaker counts it; a guarded answer is cached for the process."""
        with asking:
            if (scenario, service) in answers:
                return answers[(scenario, service)]
            info = {"adapter": reasoner.name, "model": reasoner.model,
                    "injection_suspected": suspected_injection(changes)}
            chain, verdict = judge(service, logs, metrics, spans, changes, rules)
            if verdict.get("error"):
                return chain, info | verdict  # not cached: the circuit breaker counts the failure
            answers[(scenario, service)] = chain, info | verdict
            return answers[(scenario, service)]

    def judge(service, logs, metrics, spans, changes, rules):
        """Ask the model, check its answer with the guardrails, keep it only where the rules agree."""
        try:
            answer, meta = reasoner.propose_attribution(service, bundle(service, logs, metrics, spans, changes))
        except ReasoningError as e:
            return rules, {"used": "rules", "outcome": "model unavailable: rules used", "error": str(e)}
        model, violations = check_proposal(service, answer, logs, metrics, spans, changes)
        chain = reconcile(model, rules) if model else rules
        outcome = ("rejected by guardrails: rules used" if violations else
                   "accepted: agrees with the rules" if chain is model and model.confidence == "supported" else
                   "the model declined: sent to review" if chain is model else
                   "model and rules disagree: sent to review")
        return chain, meta | {"used": "model" if chain is model else "rules", "outcome": outcome,
                              "violations": violations, "proposal": answer}

    @app.get("/scenarios/{scenario}/reasoning-input")
    def reasoning_input(scenario: str, service: str = "payments-api"):
        """Exactly what the model is shown for this scenario: a starting point to edit for POST /reasoning/try."""
        compute(scenario, service)  # 404 for an unknown scenario or service
        return bundle(service, evidence.logs(scenario), observations.metrics(scenario), evidence.spans(scenario),
                      evidence.changes(scenario))

    @app.post("/reasoning/try")
    def reasoning_try(body: TryRequest):
        """A sandbox: the same model, guardrails and rules on evidence the user writes. Nothing is stored."""
        s = body.service
        logs = [LogLine(x.id, _utc(x.time), s, x.upstream, x.status, x.flags) for x in body.failing_logs]
        metrics = [MetricSample(m.id, m.name, m.labels, m.value) for m in body.metrics]
        spans = [Span(x.id, x.trace_id, x.service, x.kind, x.peer, x.status, x.flags) for x in body.spans]
        changes = [Change(c.id, c.commit, c.author, _utc(c.time), c.target, c.kind, c.field, c.old, c.new, c.message)
                   for c in body.changes]
        ids = [x.id for x in (*logs, *metrics, *spans, *changes)]
        if len(ids) != len(set(ids)):
            raise ApiError(422, "VALIDATION", "every evidence id must be unique",
                           f"repeated: {sorted({i for i in ids if ids.count(i) > 1})}")
        rules = attribute(s, logs, metrics, spans, changes)
        view = lambda c: {"confidence": c.confidence, "explanation": c.explanation, "missing": c.missing,
                          "cause": asdict(c.cause) if c.cause else None, "links": [asdict(x) for x in c.links]}
        out = {"rules": view(rules), "injection_suspected": suspected_injection(changes)}
        if reasoner is None:
            return out | {"model": {"adapter": "rules", "outcome": "no model configured: rules only"}, "final": view(rules)}
        with asking:  # one model call at a time, as for the scenarios
            chain, verdict = judge(s, logs, metrics, spans, changes, rules)
        return out | {"model": {"adapter": reasoner.name, "model": reasoner.model} | verdict, "final": view(chain)}

    @app.get("/scenarios/{scenario}/causal-chain")
    def causal_chain(scenario: str, service: str = "payments-api"):
        """change -> field -> flag -> signal -> span, each link citing evidence, or "insufficient evidence"."""
        slo, chain, records, reasoning = build_chain(scenario, service)
        cited = {i for link in chain.links for i in link.evidence} | {r.id for r in chain.ruled_out}
        # When nothing crossed a threshold the chain is still returned, for information only (e.g. C: the shed limit).
        return {"scenario": scenario, "no_incident": slo["no_incident"], **asdict(chain),
                "evidence": {i: records[i] for i in sorted(cited)}, "reasoning": reasoning}

    @app.get("/scenarios/{scenario}/blast-radius")
    def blast_radius(scenario: str, service: str = "payments-api"):
        """R3: severity with its reason, what is affected by name (routes, pods, canary), and the internal rate
        beside the user-visible one with the retry amplification factor and its counters."""
        slo, chain, _, _ = build_chain(scenario, service)  # same 404s; the guarded chain decides UNATTRIBUTED
        policy, requests = load_policy(service, config), observations.requests(scenario)
        ev = evaluate(requests, policy, *observations.window(scenario))
        b = assess(ev, requests, policy.exclusions, observations.metrics(scenario), evidence.pods(scenario),
                   None if slo["no_incident"] else chain)
        return {"scenario": scenario, "service": service, **asdict(b)}

    @app.post("/scenarios/{scenario}/attributions", status_code=201)
    def record_attribution(scenario: str, body: EvaluationRequest, service: str = "payments-api"):
        """Writes cause_attributed (supported) or cause_declined (correlated / insufficient) to history."""
        chain = causal_chain(scenario, service)
        if chain["no_incident"]:
            raise ApiError(409, "NOT_BURNING", f"nothing to attribute: {chain['no_incident']}",
                           "R2 attributes a cause only when an indicator crosses its threshold")
        cause = chain["cause"]
        note = {"service": service, "confidence": chain["confidence"], "failure_mode": chain["failure_mode"],
                "evidence": sorted({i for link in chain["links"] for i in link["evidence"]}),
                "ruled_out": [r["id"] for r in chain["ruled_out"]],
                "reasoning": {k: chain["reasoning"].get(k) for k in ("adapter", "model", "used", "outcome", "violations")}}
        if cause:
            note |= {"object_kind": cause["kind"], "object_name": cause["target"], "field": cause["field"],
                     "previous_value": cause["old"], "current_value": cause["new"], "change_event": cause["commit"]}
        else:
            note |= {"reason": chain["explanation"], "review_requested": True}
        move(scenario, "ATTRIBUTING")  # from DETECTED, NEEDS_REVIEW (reviewer input) or after a reopen
        kind = "cause_attributed" if cause else "cause_declined"
        return {"event": audit.append_event(f"scenario-{scenario}", kind, body.actor, note), "chain": chain}

    def build_plan(scenario: str, service: str):
        """Plan from the ladder, each action through the safety chain. Decided at the end of the observed window."""
        slo, chain, _, _ = build_chain(scenario, service)
        try:
            policy = load_safety(safety_config)  # read on every call: edits to the policy apply at once
        except ValueError as e:
            raise ApiError(422, "CONFIG_INVALID", f"app/config/safety.yaml: {e}", "fix the value and the plan recovers")
        policy = replace(policy, autonomy_level=autonomy(policy.autonomy_level)["level"])  # the kill switch wins
        if slo["no_incident"]:
            return slo, chain, policy, []
        now = clock.now(scenario)
        approved = {e["note"]["action_id"]: e["actor"] for e in audit.events(f"scenario-{scenario}")
                    if e["event_type"] == "approval_granted"}
        changes, controllers = evidence.changes(scenario), evidence.controllers(scenario)
        return slo, chain, policy, [check(a, changes, controllers, policy, now, approved.get(a.id))
                                    for a in propose_plan(chain, policy)]

    @app.get("/scenarios/{scenario}/plan")
    def plan(scenario: str, service: str = "payments-api"):
        """R4: actions least to most invasive, each with its classification and its safety-chain decision."""
        slo, chain, policy, decisions = build_plan(scenario, service)
        return {"scenario": scenario, "no_incident": slo["no_incident"], "confidence": chain.confidence,
                "decided_at": clock.now(scenario).isoformat(), "autonomy_level": policy.autonomy_level,
                "approvers": list(policy.approvers), "ladder": list(policy.ladder),
                "decisions": [asdict(d) for d in decisions]}

    @app.post("/scenarios/{scenario}/plans", status_code=201)
    def record_plan(scenario: str, body: EvaluationRequest, service: str = "payments-api"):
        """Writes plan_proposed, then approval_requested for each HELD action and action_refused for each REFUSED one."""
        slo, _, _, decisions = build_plan(scenario, service)
        if slo["no_incident"]:
            raise ApiError(409, "NOT_BURNING", f"nothing to plan: {slo['no_incident']}",
                           "a plan is proposed only when an indicator crosses its threshold")
        move(scenario, "PLANNING")  # only after an attribution (or a human resume / a failed recovery)
        entity = f"scenario-{scenario}"
        events = [audit.append_event(entity, "plan_proposed", body.actor, {
            "actions": [{"action_id": d.action.id, "level": d.action.level, "verdict": d.verdict} for d in decisions]})]
        for d in decisions:
            if d.verdict == "HELD":
                holds = [g.reason for g in d.guards if g.status == "hold" and g.guard != "approval"]
                events.append(audit.append_event(entity, "approval_requested", body.actor, {
                    "action_id": d.action.id, "title": d.action.title, "reasons": holds}))
            elif d.verdict == "REFUSED":
                guard = next(g for g in d.guards if g.status == "refuse")
                events.append(audit.append_event(entity, "action_refused", body.actor, {
                    "action_id": d.action.id, "title": d.action.title, "guard": guard.guard, "reason": guard.reason}))
        return {"events": events}

    @app.post("/scenarios/{scenario}/approvals", status_code=201)
    def approve(scenario: str, body: ApprovalRequest, later: BackgroundTasks, service: str = "payments-api"):
        """Releases the holds on one action. Never releases a refusal; only an approver role may approve."""
        _, _, policy, decisions = build_plan(scenario, service)
        if body.actor == AGENT or body.actor not in policy.approvers:  # the agent never approves, whatever the config
            raise ApiError(403, "NOT_APPROVER", f"{body.actor} may not approve actions",
                           f"approvers in app/config/safety.yaml: {', '.join(policy.approvers)}")
        d = next((d for d in decisions if d.action.id == body.action_id), None)
        if d is None:
            raise ApiError(404, "NOT_FOUND", f"unknown action: {body.action_id}", "GET /scenarios/{id}/plan lists actions")
        if d.verdict == "REFUSED":
            guard = next(g for g in d.guards if g.status == "refuse")
            raise ApiError(409, "ACTION_REFUSED", f"{guard.guard}: {guard.reason}", "an approval cannot release a refusal")
        approval = next((g for g in d.guards if g.guard == "approval"), None)
        if approval.status == "pass" and approval.reason.startswith("approved by"):
            return JSONResponse({"event": None, "already": approval.reason}, status_code=200)  # replay: no new event
        if approval.reason == "not required":
            raise ApiError(409, "APPROVAL_NOT_NEEDED", "every guard passed for this action", "nothing to approve")
        holds = [g.reason for g in d.guards if g.status == "hold" and g.guard != "approval"]
        event = audit.append_event(f"scenario-{scenario}", "approval_granted", body.actor, {
            "action_id": d.action.id, "title": d.action.title, "released": holds})
        if policy.autonomy_level == "L3":  # below L3 the agent cannot act, so it is not woken
            later.add_task(autorun, scenario, f"approval granted by {body.actor}", service)
        return {"event": event}

    @app.get("/scenarios/{scenario}/incident")
    def incident_view(scenario: str):
        if observations.window(scenario) is None:
            raise ApiError(404, "NOT_FOUND", f"unknown scenario: {scenario}", "GET /scenarios lists valid ids")
        inc = incident(scenario)
        return {"scenario": scenario, "state": inc.state, "failed_attempts": inc.failed_attempts,
                "verified": inc.verified, "last_executed": inc.last_executed,
                "closures": [c["seq"] for c in inc.closures]}

    @app.post("/scenarios/{scenario}/rejections", status_code=201)
    def reject_plan(scenario: str, body: RejectRequest, service: str = "payments-api"):
        """An approver rejects a held action: AWAITING_APPROVAL -> NEEDS_REVIEW (spec Figure 5, ADR 0001)."""
        _, _, policy, decisions = build_plan(scenario, service)
        if body.actor not in policy.approvers:
            raise ApiError(403, "NOT_APPROVER", f"{body.actor} may not reject actions",
                           f"approvers in app/config/safety.yaml: {', '.join(policy.approvers)}")
        if not any(d.action.id == body.action_id for d in decisions):
            raise ApiError(404, "NOT_FOUND", f"unknown action: {body.action_id}", "GET /scenarios/{id}/plan lists actions")
        state = incident(scenario).state
        if state != "AWAITING_APPROVAL":
            raise ApiError(409, "INVALID_TRANSITION", f"incident is {state}; nothing is awaiting approval",
                           "only a held action can be rejected")
        return {"event": audit.append_event(f"scenario-{scenario}", "plan_rejected", body.actor, {
            "action_id": body.action_id, "reason": body.reason})}

    @app.post("/scenarios/{scenario}/actions", status_code=202)
    def submit(scenario: str, body: ActionRequest, service: str = "payments-api"):
        """R5. Order (Section 12): fields -> identifiers -> idempotency -> approval -> state -> safety chain.
        Action + outbox row + event are one transaction; the worker applies it exactly once."""
        entity = f"scenario-{scenario}"
        _, _, policy, decisions = build_plan(scenario, service)  # 404 for an unknown scenario or service
        d = next((d for d in decisions if d.action.id == body.action_id), None)
        if d is None:
            raise ApiError(404, "NOT_FOUND", f"unknown action: {body.action_id}",
                           "GET /scenarios/{id}/plan lists the actions; no other id is substituted")
        prior = actions.action_by_key(body.idempotency_key)
        if prior:  # checked before state, so a retry after the incident moved on still gets the original outcome
            if prior["entity_id"] != entity or prior["action_id"] != body.action_id:
                raise ApiError(409, "IDEMPOTENCY_KEY_REUSED", "this key was used for a different action",
                               f"key {body.idempotency_key} belongs to {prior['action_id']}; use a new key")
            replay = audit.append_event(entity, "action_replayed", body.actor, {
                "action_id": body.action_id, "idempotency_key": body.idempotency_key,
                "original_seq": prior["submitted_seq"]})
            outcome = store.event(prior["result_seq"]) if prior["result_seq"] else None
            return JSONResponse({"replayed": True, "status": prior["status"], "submitted": store.event(
                prior["submitted_seq"]), "outcome": outcome, "event": replay}, status_code=200)

        def reject(code, message, detail, note):
            audit.append_event(entity, "action_rejected", body.actor, {"action_id": body.action_id, "error": code,
                                                                       "message": message, **note})
            raise ApiError(409, code, message, detail)

        if d.verdict == "HELD":
            holds = [g.reason for g in d.guards if g.status == "hold" and g.guard != "approval"]
            reject("APPROVAL_MISSING", f"{d.action.title}: approval has not been granted",
                   f"one of {', '.join(policy.approvers)} must approve it first; held because: {'; '.join(holds)}",
                   {"holds": holds, "state": incident(scenario).state})
        inc = incident(scenario)
        if "EXECUTING" not in TRANSITIONS[inc.state]:
            raise ApiError(409, "INVALID_TRANSITION", f"incident is {inc.state}; an action cannot run now",
                           "propose a plan first (POST /scenarios/{id}/plans); the state is unchanged")
        if d.verdict == "REFUSED":
            g = next(g for g in d.guards if g.status == "refuse")
            reject(g.guard.upper().replace(" ", "_").replace("-", "_"), f"{g.guard}: {g.reason}",
                   "an approval cannot release a refusal; the incident keeps its state",
                   {"guard": g.guard, "reason": g.reason, "state": inc.state})
        try:
            event = actions.submit_action(entity, scenario, body.idempotency_key, asdict(d.action), body.actor)
        except sqlite3.IntegrityError:  # a concurrent duplicate won the race: answer as a replay
            return submit(scenario, body, service)
        return {"replayed": False, "status": "pending", "submitted": event}

    @app.post("/scenarios/{scenario}/fixed-in-git", status_code=201)
    def fixed_in_git(scenario: str, body: GitFixRequest, later: BackgroundTasks, service: str = "payments-api"):
        """A human reports that the fix landed through Git (the revert PR was merged and GitOps synced it): the path
        for a live change the safety chain REFUSED. Recorded as submitted then executed via git, so verification
        then measures it like any other fix. shortcut: simulated GitOps sync; a real adapter would read the cluster."""
        if body.actor == AGENT:
            raise ApiError(403, "HUMAN_ONLY", "the agent cannot report a Git merge", "a human merges the revert PR")
        _, _, _, decisions = build_plan(scenario, service)
        d = next((d for d in decisions if d.action.id == body.action_id), None)
        if d is None or not d.action.change_id:
            raise ApiError(404, "NOT_FOUND", f"unknown fix: {body.action_id}",
                           "GET /scenarios/{id}/plan lists the actions; only a config fix can land through Git")
        owner = next((g for g in d.guards if g.status == "refuse" and g.guard == "self-heal owner"), None)
        if owner is None:  # otherwise this would be a way around a HOLD and its approval
            raise ApiError(409, "NOT_A_GIT_FIX", f"{d.action.title} is {d.verdict}, not refused for a GitOps owner",
                           "an ALLOWED or HELD fix goes through POST /actions (and its approval)")
        move(scenario, "EXECUTING")  # from PLANNING only, like any action
        entity, action = f"scenario-{scenario}", asdict(d.action)
        note = {"action_id": d.action.id, "via": "git", "pull_request": body.pull_request, "reason": body.reason}
        submitted = audit.append_event(entity, "action_submitted", body.actor, note)
        executed = audit.append_event(entity, "action_executed", "gitops-sync", {
            **note, "action": action, "result": cluster.apply(scenario, action)})
        if autonomy()["level"] == "L3":  # the agent wakes and measures the Git fix like any other
            later.add_task(autorun, scenario, f"fixed in Git by {body.actor}", service)
        return {"events": [submitted, executed]}

    @app.post("/scenarios/{scenario}/verifications", status_code=201)
    def record_verification(scenario: str, body: ReasonRequest, service: str = "payments-api"):
        """Observe the indicator after the action. Recovered -> recovery_verified (closure may follow);
        not recovered -> recovery_failed -> PLANNING, and after max_verify_attempts -> ESCALATED (never loop)."""
        slo = compute(scenario, service)
        inc = incident(scenario)
        if inc.state != "VERIFYING" or not inc.last_executed:
            raise ApiError(409, "INVALID_TRANSITION", f"incident is {inc.state}; nothing has executed to verify",
                           "submit an action and let the worker run it first")
        a = inc.last_executed["action"]
        live = cluster.live_value(scenario, a["kind"], a["target"], a["field"]) if a["kind"] else None
        after = cluster.observe(scenario)
        req = slo["request_path"]
        total, errors = after or (req["total"], req["bad"])  # no recovery data: the window as observed
        result = verify(a, live, total, errors, req["objective"]) | {"action_id": a["id"],
                                                                     "observed": "after change" if after else "window"}
        entity = f"scenario-{scenario}"
        if result["symptom_resolved"]:
            return {"events": [audit.append_event(entity, "recovery_verified", body.actor, result)]}
        reason = ("cause removed but the indicator has not recovered" if result["cause_removed"]
                  else "the change did not land and the indicator has not recovered")
        events = [audit.append_event(entity, "recovery_failed", body.actor, result | {"reason": reason})]
        _, chain, policy, _ = build_plan(scenario, service)
        if inc.failed_attempts + 1 >= policy.max_verify_attempts:
            events.append(audit.append_event(entity, "incident_escalated", "platform", {
                "reason": f"recovery failed {inc.failed_attempts + 1} time(s); a human owns the outcome",
                "bundle": {"cause": {"change_event": chain.cause.commit, "object": f"{chain.cause.kind}/{chain.cause.target}",
                                     "field": chain.cause.field, "previous_value": chain.cause.old,
                                     "current_value": chain.cause.new} if chain.cause else None,
                           "confidence": chain.confidence,
                           "evidence": sorted({i for link in chain.links for i in link.evidence}),
                           "verifications": [e["note"] for e in audit.events(entity)
                                             if e["event_type"] in ("recovery_failed", "recovery_verified")],
                           "actions": [e["note"]["action_id"] for e in audit.events(entity)
                                       if e["event_type"] == "action_executed"]}}))
        return {"events": events}

    @app.post("/scenarios/{scenario}/closure", status_code=201)
    def close(scenario: str, body: ReasonRequest, service: str = "payments-api"):
        """R6: a human closes, only after a recorded verification. The closure states recovery and budget consumed."""
        slo = compute(scenario, service)
        inc = incident(scenario)
        entity = f"scenario-{scenario}"
        if inc.state != "VERIFYING" or not inc.verified:
            message = f"incident is {inc.state} with no recorded verification"
            audit.append_event(entity, "closure_refused", body.actor, {"state": inc.state, "reason": message})
            raise ApiError(409, "NOT_VERIFIED", message,
                           "record a verification first (POST /scenarios/{id}/verifications); the refusal is recorded")
        req = slo["request_path"]
        return {"event": audit.append_event(entity, "incident_closed", body.actor, {
            "note": body.reason, "recovery": inc.verified, "budget_consumed": req["budget_consumed"],
            "budget_remaining": req["budget_remaining"], "objective": req["objective"]})}

    @app.post("/scenarios/{scenario}/reopen", status_code=201)
    def reopen(scenario: str, body: ReasonRequest):
        if not body.reason.strip():
            raise ApiError(422, "VALIDATION", "reason is required to reopen", "say why the recovery did not hold")
        inc = incident(scenario)
        if inc.state != "RESOLVED":
            raise ApiError(409, "INVALID_TRANSITION", f"incident is {inc.state}, not RESOLVED",
                           "only a resolved incident can be reopened")
        return {"event": audit.append_event(f"scenario-{scenario}", "incident_reopened", body.actor, {
            "reason": body.reason, "previous_closure": inc.closures[-1]["seq"] if inc.closures else None})}

    @app.post("/scenarios/{scenario}/resume", status_code=201)
    def resume(scenario: str, body: ReasonRequest):
        """A human takes back an escalated incident: ESCALATED -> PLANNING, the escalation reason stays in history."""
        state = incident(scenario).state
        if state != "ESCALATED":
            raise ApiError(409, "INVALID_TRANSITION", f"incident is {state}, not ESCALATED",
                           "only an escalated incident can be resumed")
        return {"event": audit.append_event(f"scenario-{scenario}", "incident_resumed", body.actor,
                                            {"reason": body.reason})}

    # --- Feature 11: autonomy level, kill switch and the bounded agent ----------------------------------------
    def autonomy(configured: str | None = None) -> dict:
        """The level in force: the last autonomy_changed event, else app/config/safety.yaml."""
        changes = [e for e in audit.events("platform") if e["event_type"] == "autonomy_changed"]
        if changes:
            e = changes[-1]
            return {"level": e["note"]["level"], "source": "set", "by": e["actor"], "at": e["timestamp"],
                    "reason": e["note"]["reason"]}
        if configured is None:
            try:
                configured = load_safety(safety_config).autonomy_level
            except ValueError as e:
                raise ApiError(422, "CONFIG_INVALID", f"app/config/safety.yaml: {e}", "fix the value")
        return {"level": configured, "source": "config", "by": None, "at": None, "reason": "app/config/safety.yaml"}

    @app.get("/autonomy")
    def autonomy_view():
        return autonomy()

    @app.post("/autonomy", status_code=201)
    def set_autonomy(body: AutonomyRequest):
        """Anyone on call may lower autonomy (L0 = kill switch); only an approver may raise it. No model can call this:
        it is not one of the agent's tools."""
        now = autonomy()["level"]
        if LEVELS.index(body.level) > LEVELS.index(now):
            approvers = load_safety(safety_config).approvers
            if body.actor not in approvers:
                raise ApiError(403, "NOT_APPROVER", f"{body.actor} may not raise autonomy from {now} to {body.level}",
                               f"lowering is open to everyone; raising needs one of: {', '.join(approvers)}")
        return {"event": audit.append_event("platform", "autonomy_changed", body.actor, {
            "level": body.level, "previous": now, "reason": body.reason})}

    def agent_tools(scenario: str, service: str) -> dict:
        """The agent's allowlisted tools. Reads return stored records; writes are dry runs that record nothing."""
        def failing():
            return [x for x in evidence.logs(scenario) if x.service == service and x.status in FAILING]

        def query_metrics(a):
            return [{"id": m.id, "name": m.name, "labels": m.labels, "value": m.value}
                    for m in observations.metrics(scenario) if a.get("name") in (None, m.name)]

        def query_logs(a):
            limit = a.get("limit", 20)
            if not 1 <= limit <= 50:
                return {"error": "limit must be between 1 and 50"}
            lines = failing()
            return {"count": len(lines), "flags": dict(Counter(x.flags for x in lines)),
                    "lines": [{"id": x.id, "time": x.timestamp.isoformat(), "upstream": x.upstream, "status": x.status,
                               "flags": x.flags} for x in lines[:limit]]}

        def get_trace(a):
            spans = [s for s in evidence.spans(scenario)
                     if (s.trace_id == a["trace_id"] if "trace_id" in a else s.status in FAILING)]
            return [{"id": s.id, "trace_id": s.trace_id, "service": s.service, "kind": s.kind, "peer": s.peer,
                     "status": s.status, "flags": s.flags} for s in spans[:20]]

        def list_changes(a):
            changes = evidence.changes(scenario)
            return {"injection_suspected": suspected_injection(changes),
                    "changes": [{"id": c.id, "commit": c.commit, "author": c.author, "time": c.timestamp.isoformat(),
                                 "object": f"{c.kind}/{c.target}", "field": c.field, "old": c.old, "new": c.new,
                                 "message": f"<untrusted>{c.message}</untrusted>"} for c in changes]}

        def propose_attribution(a):
            slo, chain, _, reasoning = build_chain(scenario, service)
            c = chain.cause
            return {"no_incident": slo["no_incident"], "confidence": chain.confidence, "missing": chain.missing,
                    "cause": {"change_id": c.id, "commit": c.commit, "object": f"{c.kind}/{c.target}", "field": c.field,
                              "old": c.old, "new": c.new} if c else None,
                    "ruled_out": [r.id for r in chain.ruled_out], "model": reasoning.get("outcome")}

        def propose_plan_(a):
            _, _, _, decisions = build_plan(scenario, service)
            return {"actions": [{"action_id": d.action.id, "level": d.action.level, "verdict": d.verdict,
                                 "reason": d.reason, "change_id": d.action.change_id} for d in decisions]}

        def open_revert_pr(a):
            c = next((c for c in evidence.changes(scenario) if c.id == a["change_id"]), None)
            if c is None:  # never the nearest id
                return {"error": f"unknown change id: {a['change_id']}"}
            repo = next((r for r, kinds in load_safety(safety_config).repositories.items() if c.kind in kinds), None)
            return {"dry_run": True, "would": f"open a pull request in {repo or 'an unknown repository'} reverting commit "
                                              f"{c.commit}: {c.kind}/{c.target} {c.field} {c.new} -> {c.old}",
                    "note": "the revert-PR saga (Feature 5) is not built: nothing was opened"}

        # L3 act tools: the same commands a human calls, as actor "agent", so every check a human meets applies.
        def guarded(command, *args):
            try:
                r = command(*args)
            except ApiError as e:  # a refusal is a result the agent must respect, never an error to retry around
                return {"refused": True, **e.body}
            return json.loads(r.body) if isinstance(r, JSONResponse) else r

        def get_incident(a):
            return incident_view(scenario)

        def record_attribution_(a):
            r = guarded(record_attribution, scenario, EvaluationRequest(actor=AGENT), service)
            return r if r.get("refused") else {"event": r["event"]["event_type"], "seq": r["event"]["seq"],
                                               "confidence": r["chain"]["confidence"]}

        def record_plan_(a):
            r = guarded(record_plan, scenario, EvaluationRequest(actor=AGENT), service)
            return r if r.get("refused") else {"events": [e["event_type"] for e in r["events"]], **propose_plan_(a)}

        def submit_action(a):
            # one key per attempt: a retry of the same attempt replays; a new attempt after a failed recovery is new
            attempt = 1 + sum(e["event_type"] == "action_submitted" for e in audit.events(f"scenario-{scenario}"))
            key = f"agent-{scenario}-{a['action_id']}-{attempt}"
            r = guarded(submit, scenario, ActionRequest(actor=AGENT, action_id=a["action_id"], idempotency_key=key),
                        service)
            return r if r.get("refused") else {"status": r["status"], "replayed": r["replayed"],
                                               "seq": r["submitted"]["seq"]}

        def verify_recovery(a):
            deadline = time.monotonic() + worker_wait  # the worker is its own process: give it time to apply
            while incident(scenario).state == "EXECUTING" and time.monotonic() < deadline:
                time.sleep(0.25)
            r = guarded(record_verification, scenario, ReasonRequest(actor=AGENT, reason="agent verification"), service)
            if r.get("refused"):
                return r
            result = next(e["note"] for e in r["events"] if e["event_type"] in ("recovery_verified", "recovery_failed"))
            return {**{k: result.get(k) for k in ("cause_removed", "symptom_resolved", "sli_after", "objective",
                                                  "live_value", "expected_value", "reason")},
                    "events": [e["event_type"] for e in r["events"]], "state": incident(scenario).state}

        return {"query_metrics": query_metrics, "query_logs": query_logs, "get_trace": get_trace,
                "list_changes": list_changes, "get_incident": get_incident, "propose_attribution": propose_attribution,
                "propose_plan": propose_plan_, "open_revert_pr": open_revert_pr,
                "record_attribution": record_attribution_, "record_plan": record_plan_, "submit_action": submit_action,
                "verify_recovery": verify_recovery}

    def start_agent(scenario: str, service: str, planner, actor: str, trigger: str) -> dict:
        slo = compute(scenario, service)  # 404 for an unknown scenario or service
        goal = (f"Scenario {scenario}: is {service} really burning, what broke, and what is safe to do? "
                + ("Indicator: " + slo["no_incident"] if slo["no_incident"] else "An indicator crossed its threshold."))
        run = run_agent(goal, planner, agent_tools(scenario, service), lambda: autonomy()["level"])
        return audit.append_event(f"scenario-{scenario}", "agent_run", actor, {"trigger": trigger, **asdict(run)})

    def autorun(scenario: str, trigger: str, service: str = "payments-api"):
        """Feature 11: the agent starts by itself on a new incident and after an approval (agent_autorun in
        app/config/safety.yaml). It runs after the response is sent; a failure is recorded, never raised."""
        try:
            mode = load_safety(safety_config).agent_autorun
            if mode != "off":
                start_agent(scenario, service, reasoner if mode == "model" and reasoner else RulesPlanner(),
                            AGENT, trigger)
        except Exception as e:  # noqa: BLE001 - the incident must not fail because the agent did
            audit.append_event(f"scenario-{scenario}", "agent_failed", AGENT,
                               {"trigger": trigger, "error": f"{type(e).__name__}: {str(e)[:200]}"})

    @app.post("/scenarios/{scenario}/agent-runs", status_code=201)
    def agent_run(scenario: str, body: AgentRequest, service: str = "payments-api"):
        """Runs the bounded agent once and records its whole trajectory as one agent_run event. Below L3 it changes
        no incident state and no cluster object. At L3 it acts only through the guarded commands; it never approves."""
        planner = reasoner if body.planner == "model" and reasoner else RulesPlanner()
        return {"event": start_agent(scenario, service, planner, body.actor, f"started by {body.actor}")}

    @app.get("/scenarios/{scenario}/agent-runs")
    def agent_runs(scenario: str):
        return [e for e in audit.events(f"scenario-{scenario}") if e["event_type"] == "agent_run"]

    @app.get("/reasoning")
    def reasoning_status():
        """Which reasoning adapter runs, and whether its circuit breaker has fallen back to rules only."""
        if reasoner is None:
            return {"adapter": "rules", "model": None, "breaker_open": False, "degraded": None}
        return reasoner.status()

    @app.get("/history/{entity_id}")
    def history(entity_id: str):
        return audit.events(entity_id)

    return app


load_env_file()  # NVIDIA_API_KEY etc. from the git-ignored .env, before the app reads the environment
app = create_app()
