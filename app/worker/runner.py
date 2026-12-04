"""Outbox consumer (R5). Each pending action is applied, then its outcome is recorded exactly once.

The apply is idempotent and the record is guarded by pending -> done, so a crash between the two, or two workers
racing, can repeat the apply harmlessly but never records the outcome twice.
"""
from app.core.ports import ActionStore, Remediation


def drain(store: ActionStore, cluster: Remediation) -> int:
    done = 0
    for job in store.pending_outbox():
        action, scenario = job["action"], job["scenario"]
        result = cluster.apply(scenario, action)
        note = {"action_id": action["id"], "idempotency_key": job["idempotency_key"], "action": action,
                "result": result}
        events = [(job["entity_id"], "action_executed", "worker", note)]
        if action["kind"] is None:  # an escalation: a human now owns the outcome
            events.append((job["entity_id"], "incident_escalated", "worker",
                           {"reason": action["title"], "action_id": action["id"]}))
        done += store.complete_outbox(job["seq"], events)
    return done
