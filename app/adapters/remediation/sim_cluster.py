"""Simulated cluster: the Remediation port without a real Kubernetes API.

Live config starts at the latest committed value for each field and changes only through apply(). What the indicator
does after a change comes from the fixture's "recovery" outcomes, so H ("the prior revision is also broken") is data,
not code. shortcut: in-process simulation; a real adapter would PATCH the object through the Kubernetes API.
"""
from app.adapters.store.sqlite import SqliteStore


class SimCluster:
    def __init__(self, store: SqliteStore):
        self.store = store

    @staticmethod
    def _key(kind, target, field):
        return f"{kind}/{target}:{field}"

    def live_value(self, scenario, kind, target, field):
        rows = self.store._read("SELECT value FROM cluster WHERE scenario=? AND object=?",
                                (scenario, self._key(kind, target, field)))
        if rows:
            return rows[0][0]
        committed = [c for c in self.store.changes(scenario) if (c.kind, c.target, c.field) == (kind, target, field)]
        return max(committed, key=lambda c: c.timestamp).new if committed else None

    def apply(self, scenario, action):
        """Idempotent: setting a field to the value it already has changes nothing and says so."""
        if action.get("kind") is None:
            return {"applied": False, "changed": "nothing", "note": action["title"]}
        before = self.live_value(scenario, action["kind"], action["target"], action["field"])
        if before == action["value"]:
            return {"applied": False, "previous": before, "value": action["value"], "note": "already at this value"}
        with self.store.lock, self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO cluster VALUES (?,?,?)",
                                  (scenario, self._key(action["kind"], action["target"], action["field"]),
                                   action["value"]))
        return {"applied": True, "previous": before, "value": action["value"]}

    def observe(self, scenario):
        """(requests, errors) the fixture says follow the live config; None = no recovery data, the fault persists."""
        for r in self.store.recovery(scenario):
            if self.live_value(scenario, r["kind"], r["target"], r["field"]) == r["value"]:
                return r["requests"], r["errors"]
        return None
