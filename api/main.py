"""FastAPI driving adapter: feature 1 "Is it really burning?" (R1), feature 2 "What broke?" (R2)."""
import os
from dataclasses import asdict, replace
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from adapters.config import load_policy
from adapters.sqlite_store import SqliteStore
from core.attribute import attribute, unknown_evidence
from core.observe import EXCLUSIONS, evaluate, evaluate_metrics
from core.ports import AuditStore, EvidenceStore, ObservationStore

WEB = Path(__file__).resolve().parent.parent / "web" / "index.html"


class ApiError(Exception):
    def __init__(self, status: int, error: str, message: str, detail: str):
        self.status, self.body = status, {"error": error, "message": message, "detail": detail}


class EvaluationRequest(BaseModel):
    actor: str = Field("sre-demo", min_length=1)
    exclusions: list[str] | None = None  # None = use config/slo.yaml


def create_app(db_path: str | None = None, config_path: str | None = None) -> FastAPI:
    store = SqliteStore(db_path or os.environ.get("DB_PATH", "data/ops.db"))
    observations: ObservationStore = store
    audit: AuditStore = store
    evidence: EvidenceStore = store
    config = config_path or os.environ.get("SLO_CONFIG", "config/slo.yaml")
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
            raise ApiError(404, "NOT_FOUND", f"unknown service: {service}", "services are listed in config/slo.yaml")
        except ValueError as e:
            raise ApiError(422, "CONFIG_INVALID", f"config/slo.yaml: {e}", "fix the value and the page recovers on its own")
        configured = policy.exclusions
        try:
            _ = [EXCLUSIONS[n] for n in configured]
        except KeyError as e:
            raise ApiError(422, "CONFIG_INVALID", f"config/slo.yaml: unknown exclusion rule {e}",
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
        }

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

    @app.get("/scenarios/{scenario}/causal-chain")
    def causal_chain(scenario: str, service: str = "payments-api"):
        """change -> field -> flag -> signal -> span, each link citing evidence, or "insufficient evidence"."""
        compute(scenario, service)  # same 404s as /slo for an unknown scenario or service; never guessed
        logs, spans, changes = evidence.logs(scenario), evidence.spans(scenario), evidence.changes(scenario)
        metrics = observations.metrics(scenario)
        chain = attribute(service, logs, metrics, spans, changes)
        records = {x.id: {"type": t, **asdict(x)} for t, items in
                   (("log", logs), ("span", spans), ("change", changes), ("metric", metrics)) for x in items}
        assert not unknown_evidence(chain, set(records)), "chain cites evidence that does not exist"
        cited = {i for link in chain.links for i in link.evidence} | {r.id for r in chain.ruled_out}
        return {"scenario": scenario, **asdict(chain), "evidence": {i: records[i] for i in sorted(cited)}}

    @app.get("/history/{entity_id}")
    def history(entity_id: str):
        return audit.events(entity_id)

    return app


app = create_app()
