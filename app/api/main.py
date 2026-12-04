"""FastAPI driving adapter: feature 1 "Is it really burning?" (R1), feature 2 "What broke?" (R2),
feature 3 "Is it safe to act?" (R4 plan + safety chain, R5 idempotent execution, R6 verify and close),
feature 4 "What does waiting cost?" (R4)."""
import os
import sqlite3
from dataclasses import asdict, replace
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from app.adapters.clock import make_clock
from app.adapters.config import load_policy, load_safety
from app.adapters.remediation.sim_cluster import SimCluster
from app.adapters.store.sqlite import SqliteStore
from app.core.lifecycle import TRANSITIONS, InvalidTransition, fold, require, verify
from app.core.attribution.attribute import attribute, no_incident, unknown_evidence
from app.core.safety.chain import check, propose_plan
from app.core.safety.cost import WAITS, weigh
from app.core.slo.compute import EXCLUSIONS, evaluate, evaluate_metrics
from app.core.ports import ActionStore, AuditStore, Clock, EvidenceStore, ObservationStore, Remediation

WEB = Path(__file__).resolve().parents[2] / "web" / "index.html"


class ApiError(Exception):
    def __init__(self, status: int, error: str, message: str, detail: str):
        self.status, self.body = status, {"error": error, "message": message, "detail": detail}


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


class ReasonRequest(BaseModel):
    actor: str = Field(..., min_length=1)
    reason: str = Field("", max_length=2000)


def create_app(db_path: str | None = None, config_path: str | None = None, safety_path: str | None = None) -> FastAPI:
    store = SqliteStore(db_path or os.environ.get("DB_PATH", "data/ops.db"))
    observations: ObservationStore = store
    audit: AuditStore = store
    evidence: EvidenceStore = store
    actions: ActionStore = store
    cluster: Remediation = SimCluster(store)
    clock: Clock = make_clock(os.environ.get("CLOCK", "fixture"), store)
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

    @app.get("/health")
    def health():
        return {"status": "ok", "scenarios": len(store.scenarios())}

    @app.get("/scenarios")
    def scenarios():
        return store.scenarios()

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
        chain = attribute(service, logs, metrics, spans, changes)
        records = {x.id: {"type": t, **asdict(x)} for t, items in
                   (("log", logs), ("span", spans), ("change", changes), ("metric", metrics)) for x in items}
        assert not unknown_evidence(chain, set(records)), "chain cites evidence that does not exist"
        return slo, chain, records

    @app.get("/scenarios/{scenario}/causal-chain")
    def causal_chain(scenario: str, service: str = "payments-api"):
        """change -> field -> flag -> signal -> span, each link citing evidence, or "insufficient evidence"."""
        slo, chain, records = build_chain(scenario, service)
        cited = {i for link in chain.links for i in link.evidence} | {r.id for r in chain.ruled_out}
        # When nothing crossed a threshold the chain is still returned, for information only (e.g. C: the shed limit).
        return {"scenario": scenario, "no_incident": slo["no_incident"], **asdict(chain),
                "evidence": {i: records[i] for i in sorted(cited)}}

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
                "ruled_out": [r["id"] for r in chain["ruled_out"]]}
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
        slo, chain, _ = build_chain(scenario, service)
        try:
            policy = load_safety(safety_config)  # read on every call: edits to the policy apply at once
        except ValueError as e:
            raise ApiError(422, "CONFIG_INVALID", f"app/config/safety.yaml: {e}", "fix the value and the plan recovers")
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

    @app.get("/scenarios/{scenario}/cost-of-waiting")
    def cost_of_waiting(scenario: str, wait: int = 10, service: str = "payments-api"):
        """F4: budget lost by waiting `wait` minutes vs the safety chain's verdict on the fix: act, wait or page."""
        if wait not in WAITS:
            raise ApiError(422, "VALIDATION", f"wait must be one of {list(WAITS)} minutes, got {wait}", "choose 5 or 10")
        slo, chain, _, decisions = build_plan(scenario, service)
        ev = slo["request_path"]
        result = weigh(ev["burn_rate"], slo["policy"]["window_days"], ev["budget_remaining"], wait, decisions)
        return {"scenario": scenario, "service": service, "burn_rate": ev["burn_rate"],
                "cause_confidence": chain.confidence, **asdict(result)}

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
    def approve(scenario: str, body: ApprovalRequest, service: str = "payments-api"):
        """Releases the holds on one action. Never releases a refusal; only an approver role may approve."""
        _, _, policy, decisions = build_plan(scenario, service)
        if body.actor not in policy.approvers:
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
        return {"event": audit.append_event(f"scenario-{scenario}", "approval_granted", body.actor, {
            "action_id": d.action.id, "title": d.action.title, "released": holds})}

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

    @app.get("/history/{entity_id}")
    def history(entity_id: str):
        return audit.events(entity_id)

    return app


app = create_app()
