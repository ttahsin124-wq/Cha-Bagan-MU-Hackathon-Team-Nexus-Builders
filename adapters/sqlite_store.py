"""SQLite implementation of ObservationStore, EvidenceStore and AuditStore. Survives restarts.
shortcut: SQLite file instead of Postgres because Docker is not installed yet; swap when deploy/ exists."""
import json
import sqlite3
import threading
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from core.model import Change, LogLine, MetricSample, Request, Span

SCHEMA = """
CREATE TABLE IF NOT EXISTS scenarios (id TEXT PRIMARY KEY, title TEXT, start_utc TEXT, end_utc TEXT);
CREATE TABLE IF NOT EXISTS requests (scenario TEXT, id TEXT, ts_utc TEXT, route TEXT, service TEXT, outcome TEXT,
  attempt_number INT, is_canary INT, mesh_rejected INT, latency_ms INT, PRIMARY KEY (scenario, id));
CREATE TABLE IF NOT EXISTS metrics (scenario TEXT, id TEXT, name TEXT, labels TEXT, value REAL,
  PRIMARY KEY (scenario, id));
CREATE TABLE IF NOT EXISTS evidence (scenario TEXT, id TEXT, kind TEXT, body TEXT, PRIMARY KEY (scenario, id));
CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, entity_id TEXT, event_type TEXT,
  actor TEXT, ts_utc TEXT, note TEXT);
-- events is append-only: no UPDATE or DELETE anywhere in this codebase.
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
"""


class SqliteStore:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.RLock()  # one connection shared by FastAPI's worker threads: one query at a time
        self.db.executescript(SCHEMA)

    def ingest(self, fx) -> int:
        """Idempotent: re-ingesting the same fixture adds nothing (same id = same observation)."""
        with self.lock, self.db:
            self.db.execute("INSERT OR IGNORE INTO scenarios VALUES (?,?,?,?)",
                            (fx.scenario, fx.title, fx.start.isoformat(), fx.end.isoformat()))
            before = self.db.total_changes
            self.db.executemany("INSERT OR IGNORE INTO requests VALUES (?,?,?,?,?,?,?,?,?,?)", [
                (fx.scenario, r.id, r.timestamp.isoformat(), r.route, r.service, r.outcome, r.attempt_number,
                 r.is_canary, r.mesh_rejected, r.latency_ms) for r in fx.requests])
            self.db.executemany("INSERT OR IGNORE INTO metrics VALUES (?,?,?,?,?)", [
                (fx.scenario, m.id, m.name, json.dumps(m.labels), m.value) for m in fx.metrics])
            self.db.executemany("INSERT OR IGNORE INTO evidence VALUES (?,?,?,?)", [
                (fx.scenario, x.id, kind, json.dumps(asdict(x), default=str))
                for kind, items in (("change", fx.changes), ("log", fx.logs), ("span", fx.spans)) for x in items])
            return self.db.total_changes - before

    def _read(self, sql, params=()):
        with self.lock:
            return self.db.execute(sql, params).fetchall()

    def scenarios(self) -> list[dict]:
        rows = self._read("SELECT id, title, start_utc, end_utc FROM scenarios ORDER BY id")
        return [{"id": i, "title": t, "start": s, "end": e} for i, t, s, e in rows]

    def window(self, scenario):
        row = self._read("SELECT start_utc, end_utc FROM scenarios WHERE id=?", (scenario,))
        return (datetime.fromisoformat(row[0][0]), datetime.fromisoformat(row[0][1])) if row else None

    def requests(self, scenario):
        rows = self._read("SELECT id, ts_utc, route, service, outcome, attempt_number, is_canary, "
                               "mesh_rejected, latency_ms FROM requests WHERE scenario=?", (scenario,))
        return [Request(i, datetime.fromisoformat(ts), ro, sv, oc, an, bool(c), bool(mr), lat)
                for i, ts, ro, sv, oc, an, c, mr, lat in rows]

    def metrics(self, scenario):
        rows = self._read("SELECT id, name, labels, value FROM metrics WHERE scenario=?", (scenario,))
        return [MetricSample(i, n, json.loads(lb), v) for i, n, lb, v in rows]

    def _evidence(self, scenario, kind):
        rows = self._read("SELECT body FROM evidence WHERE scenario=? AND kind=? ORDER BY id", (scenario, kind))
        return [json.loads(b) for (b,) in rows]

    def changes(self, scenario):
        return [Change(**{**b, "timestamp": datetime.fromisoformat(b["timestamp"])})
                for b in self._evidence(scenario, "change")]

    def logs(self, scenario):
        return [LogLine(**{**b, "timestamp": datetime.fromisoformat(b["timestamp"])})
                for b in self._evidence(scenario, "log")]

    def spans(self, scenario):
        return [Span(**b) for b in self._evidence(scenario, "span")]

    def append_event(self, entity_id, event_type, actor, note):
        ts = datetime.now(timezone.utc).isoformat()
        with self.lock, self.db:
            cur = self.db.execute("INSERT INTO events (entity_id, event_type, actor, ts_utc, note) VALUES (?,?,?,?,?)",
                                  (entity_id, event_type, actor, ts, json.dumps(note)))
        return {"seq": cur.lastrowid, "entity_id": entity_id, "event_type": event_type, "actor": actor,
                "timestamp": ts, "note": note}

    def events(self, entity_id):
        rows = self._read("SELECT seq, event_type, actor, ts_utc, note FROM events WHERE entity_id=? ORDER BY seq",
                               (entity_id,))
        return [{"seq": s, "entity_id": entity_id, "event_type": e, "actor": a, "timestamp": t, "note": json.loads(n)}
                for s, e, a, t, n in rows]
