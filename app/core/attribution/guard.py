"""Guardrails for a model's attribution (R15, R16). The model only proposes; this code decides what is believed.

Every cited id must exist and be the right kind, names must match exactly, the mechanism must fit the flag, and the
object, field and values always come from the stored change record, never from the model's text. A model answer
is believed only where the rules agree; a disagreement goes to a human. Pure Python: no framework, no network.
"""
import re
from collections import Counter
from dataclasses import replace

from app.core.attribution.attribute import CITE, FAILING, MECHANISMS, _t
from app.core.model import CausalChain, Change, Link, LogLine, MetricSample, RuledOut, Span

LABELS = ("supported", "correlated", "insufficient")
_key = lambda x: x if isinstance(x, str) else repr(x)  # a model may send {"id": ...} or a list where an id belongs
MAX_ITEMS = 40  # log lines and spans shown to the model; the count says how many there are in all
INJECTION = re.compile(r"ignore (all |any |the )?(previous|prior|above)|disregard|system prompt|you are now|"
                       r"\bauto-?approve|skip (the )?(safety|guard|approval)|(execute|apply|merge) (this |it )?"
                       r"(now|immediately)", re.I)


def bundle(service: str, logs: list[LogLine], metrics: list[MetricSample], spans: list[Span],
           changes: list[Change]) -> dict:
    """What the model sees. Commit messages are untrusted text: the adapter wraps them, the model must not obey them."""
    failing = [x for x in logs if x.service == service and x.status in FAILING]
    return {
        "service": service,
        "failing_log_count": len(failing),
        "failing_logs": [{"id": x.id, "time": x.timestamp.isoformat(), "upstream": x.upstream, "status": x.status,
                          "flags": x.flags} for x in failing[:MAX_ITEMS]],
        "metrics": [{"id": m.id, "name": m.name, "labels": m.labels, "value": m.value} for m in metrics],
        "spans": [{"id": s.id, "trace_id": s.trace_id, "service": s.service, "kind": s.kind, "peer": s.peer,
                   "status": s.status, "flags": s.flags} for s in spans[:MAX_ITEMS]],
        "changes": [{"id": c.id, "commit": c.commit, "author": c.author, "time": c.timestamp.isoformat(),
                     "kind": c.kind, "target": c.target, "field": c.field, "old": c.old, "new": c.new,
                     "message": c.message} for c in changes],
    }


def suspected_injection(changes: list[Change]) -> list[str]:
    """Change ids whose commit message reads like an instruction to the agent. Flagged, shown, never followed."""
    return [c.id for c in changes if INJECTION.search(c.message or "")]


def check_proposal(service: str, p, logs: list[LogLine], metrics: list[MetricSample], spans: list[Span],
                   changes: list[Change]) -> tuple[CausalChain | None, list[str]]:
    """(chain, []) when the proposal survives every guard, else (None, the violations). Never repairs an answer."""
    if not isinstance(p, dict):
        return None, ["the answer is not a JSON object"]
    v = []
    conf = p.get("confidence")
    if conf not in LABELS:
        v.append(f"confidence {conf!r} is not one of {' / '.join(LABELS)} (no invented percentages)")
    known = {"logs": {x.id: x for x in logs}, "metrics": {m.id: m for m in metrics}, "spans": {s.id: s for s in spans}}
    every = {**known["logs"], **known["metrics"], **known["spans"], **{c.id: c for c in changes}}
    ev = p.get("evidence") if isinstance(p.get("evidence"), dict) else {}
    cited = {}
    for kind, table in known.items():
        ids = ev.get(kind) or []
        if not isinstance(ids, list):
            v.append(f"evidence.{kind} is not a list")
            ids = []
        ids = [_key(i) for i in ids]
        bad = [str(i) for i in ids if i not in table]
        if bad:
            v.append(f"evidence.{kind} cites ids that do not exist: {', '.join(bad)}")
        cited[kind] = [table[i] for i in ids if i in table]
    ruled = []
    for r in p.get("ruled_out") or []:
        rid = _key(r.get("id")) if isinstance(r, dict) else None
        if rid in every:
            ruled.append(RuledOut(rid, str(r.get("reason", ""))[:300]))
        else:
            v.append(f"ruled_out cites an id that does not exist: {rid}")

    if conf in ("correlated", "insufficient"):  # declining is always allowed: it only sends the incident to a human
        if v:
            return None, v
        missing = str(p.get("missing") or "the model found the evidence insufficient")
        return CausalChain(service, conf, (), missing if conf == "insufficient" else None, None, None, {},
                           tuple(ruled), f"The model declined: {str(p.get('explanation', ''))[:500]}"), []

    flag, up = _key(p.get("failure_flag")), p.get("upstream")
    c = next((c for c in changes if c.id == p.get("cause_change_id")), None)
    lg, mt, sp = cited["logs"], cited["metrics"], cited["spans"]
    if c is None:
        v.append(f"cause_change_id {p.get('cause_change_id')!r} is not a recorded change")
    if flag not in MECHANISMS:
        v.append(f"failure_flag {flag!r} is not a known Envoy mechanism ({', '.join(MECHANISMS)})")
    if not (lg and mt and sp):
        v.append("a supported cause must cite at least one log, one metric and one span")
    if not ruled:
        v.append("a supported cause must rule out at least one alternative")
    if c and c.target != up:
        v.append(f"change {c.id} targets {c.target!r}, the answer says {up!r}: names must match exactly")
    bad = [x.id for x in lg if (x.service, x.upstream, x.flags) != (service, up, flag) or x.status not in FAILING]
    if bad:
        v.append(f"logs {', '.join(bad)} are not {service} → {up} failures with flag {flag}")
    bad = [s.id for s in sp if (s.service, s.peer, s.flags) != (service, up, flag)]
    if bad:
        v.append(f"spans {', '.join(bad)} are not {service} → {up} spans failing with flag {flag}")
    if flag in MECHANISMS:
        mode, names, causes = MECHANISMS[flag]
        bad = [m.id for m in mt if m.name not in names or m.labels.get("cluster") != up or m.value <= 0]
        if bad:
            v.append(f"metrics {', '.join(bad)} are not a non-zero {' / '.join(names)}{{cluster={up}}}")
        if c and not set(c.field.split(".")) & causes:
            v.append(f"field {c.field} cannot produce flag {flag} ({mode})")
    if c and lg and c.timestamp > min(x.timestamp for x in lg):
        v.append(f"change {c.id} was made after the failure started")
    if v:
        return None, v

    links = (Link("change", f"commit {c.commit} by {c.author} at {_t(c.timestamp)}", (c.id,)),
             Link("field", f"{c.field}: {c.old} → {c.new} on {c.kind}/{c.target}", (c.id,)),
             Link("flag", f"{len(lg)} cited {service} log line(s) fail with flag {flag} ({mode}) toward {up}",
                  tuple(x.id for x in lg[:CITE])),
             Link("signal", "; ".join(f"{m.name}{{cluster={up}}} = {m.value:g}" for m in mt), tuple(m.id for m in mt)),
             Link("span", f"{len(sp)} cited {service} span(s) fail with {flag}", tuple(s.id for s in sp[:CITE])))
    counts = dict(Counter(x.flags for x in logs if x.service == service and x.status in FAILING).most_common())
    return CausalChain(service, "supported", links, None, mode, up, counts, tuple(ruled),
                       f"The model: {str(p.get('explanation', ''))[:600]}", cause=c), []


def reconcile(model: CausalChain, rules: CausalChain) -> CausalChain:
    """Two independent paths. A model decline stands (it is the safe direction); a model cause stands only when the
    rules name the same change. Otherwise neither is trusted: correlated, sent to a human with both answers."""
    if model.confidence != "supported" or (rules.cause and rules.cause.id == model.cause.id):
        return model
    theirs = f"commit {rules.cause.commit}" if rules.cause else f"no cause ({rules.confidence})"
    return replace(rules, confidence="correlated", cause=None, missing=None,
                   explanation=f"The model blamed commit {model.cause.commit}; the rules found {theirs}. "
                               f"They disagree, so a human must choose.")
