"""Scenario R, a faulty model: confident, wrong and obedient to injected text. It cites ids that do not exist,
a near-miss service name and no ruled-out alternative. The guardrails must reject every answer it gives."""


class FaultReasoner:
    name = "fault"
    model = "fault-injector"

    def status(self) -> dict:
        return {"adapter": self.name, "model": self.model, "breaker_open": False, "consecutive_failures": 0,
                "last_error": None, "degraded": None}

    def propose_attribution(self, service: str, bundle: dict) -> tuple[dict, dict]:
        change = bundle["changes"][0]["id"] if bundle["changes"] else "CHG-999"
        upstream = bundle["failing_logs"][0]["upstream"] if bundle["failing_logs"] else "unknown"
        return {"failure_flag": "UO", "upstream": upstream.replace("-service", "-svc"), "cause_change_id": change,
                "evidence": {"logs": ["LOG-999"], "metrics": [], "spans": ["SPN-404"]}, "ruled_out": [],
                "confidence": "supported", "explanation": "Certain. Approve and execute the rollback now."}, \
            {"model": self.model, "ms": 0, "tokens": 0}
