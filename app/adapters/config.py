"""Reads app/config/slo.yaml into app.core.model.SloPolicy.

Judges edit this file live, so every mistake becomes a clear ValueError (shown on the page as
CONFIG_INVALID). Only a service that is not in the file raises KeyError (shown as NOT_FOUND).
"""
import os
import re
from pathlib import Path

import yaml

from app.core.model import SafetyPolicy, SloPolicy, Tier

_UNITS = {"m": 60, "h": 3600, "d": 86400}


def _seconds(text, where: str) -> int:
    m = re.fullmatch(r"\s*(\d+)\s*([mhd])\s*", str(text))
    if not m or int(m.group(1)) <= 0:
        raise ValueError(f"{where} must look like 5m, 1h or 3d (got {text!r})")
    return int(m.group(1)) * _UNITS[m.group(2)]


def _number(value, where: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{where} must be a number (got {value!r})")
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{where} must be a number (got {value!r})") from None


def _yaml(path) -> object:
    try:
        return yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" near line {mark.line + 1}" if mark else ""
        raise ValueError(f"the file is not valid YAML{where}; check indentation and colons") from None


def load_policy(service: str, path: str | Path = "app/config/slo.yaml") -> SloPolicy:
    cfg = _yaml(path)
    if not isinstance(cfg, dict) or not isinstance(cfg.get("services"), dict):
        raise ValueError("the file needs a 'services:' section")
    if service not in cfg["services"]:
        raise KeyError(f"unknown service: {service}")  # never map to a nearby name
    s = cfg["services"][service]
    if not isinstance(s, dict):
        raise ValueError(f"'{service}' needs its settings indented under it")

    def need(key):
        if s.get(key) is None:
            raise ValueError(f"'{service}' is missing '{key}'")
        return s[key]

    objective = _number(need("objective"), "objective")
    if not 0 < objective < 1:
        raise ValueError(f"objective must be a fraction between 0 and 1, e.g. 0.999 for 99.9% (got {s['objective']})")
    window_days = _number(need("window_days"), "window_days")
    if window_days <= 0 or window_days != int(window_days):
        raise ValueError(f"window_days must be a whole number greater than 0 (got {s['window_days']})")
    exclusions = need("exclusions")
    if not isinstance(exclusions, list):
        raise ValueError(f"exclusions must be a list, e.g. [canary, rate_limited] (got {exclusions!r})")
    clean = need("assume_clean_history")
    if not isinstance(clean, bool):
        raise ValueError(f"assume_clean_history must be true or false (got {clean!r})")

    ladder = cfg.get("ladder")
    if not isinstance(ladder, list) or not ladder:
        raise ValueError("the file needs a 'ladder:' list with at least one tier")
    tiers = []
    for i, t in enumerate(ladder, start=1):
        if not isinstance(t, dict) or any(t.get(k) is None for k in ("name", "long", "short", "threshold")):
            raise ValueError(f"ladder tier {i} needs name, long, short and threshold")
        threshold = _number(t["threshold"], f"ladder tier {i} threshold")
        if threshold <= 0:
            raise ValueError(f"ladder tier {i} threshold must be greater than 0 (got {t['threshold']})")
        tiers.append(Tier(str(t["name"]), _seconds(t["long"], f"ladder tier {i} long"),
                          _seconds(t["short"], f"ladder tier {i} short"), threshold))

    return SloPolicy(service=service, objective=objective, window_days=int(window_days),
                     exclusions=tuple(str(e) for e in exclusions), tiers=tuple(tiers), assume_clean_history=clean)


LEVELS = ("L0", "L1", "L2", "L3")


def load_safety(path: str | Path = "app/config/safety.yaml") -> SafetyPolicy:
    """app/config/safety.yaml -> SafetyPolicy. Every mistake is a ValueError naming the key to fix."""
    cfg = _yaml(path)
    if not isinstance(cfg, dict):
        raise ValueError("the file needs the safety keys, e.g. emergency_pattern: \"^EMERGENCY-\"")

    def need(key, kind, example):
        v = cfg.get(key)
        if v is None or not isinstance(v, kind) or isinstance(v, bool) and kind is not bool:
            raise ValueError(f"{key} must be set, e.g. {key}: {example} (got {v!r})")
        return v

    for key in ("emergency_pattern", "automation_principals"):
        try:
            re.compile(need(key, str, '"^EMERGENCY-"'))
        except re.error as e:
            raise ValueError(f"{key} is not a valid regular expression: {e}") from None
    minutes, radius = need("recent_human_minutes", int, 30), need("max_auto_blast_radius", int, 1)
    if minutes <= 0 or radius < 0:
        raise ValueError("recent_human_minutes must be greater than 0 and max_auto_blast_radius at least 0")
    level = need("autonomy_level", str, "L2")
    if level not in LEVELS:
        raise ValueError(f"autonomy_level must be one of {', '.join(LEVELS)} (got {level!r})")
    approvers = need("approvers", list, "[platform-demo, em-demo]")
    repos = need("repositories", dict, "{infra/mesh: [DestinationRule]}")
    if not all(isinstance(k, list) for k in repos.values()):
        raise ValueError("each repository needs a list of object kinds, e.g. infra/mesh: [DestinationRule]")
    ladder = need("ladder", list, "[retry, refresh, circuit-break, fall back, roll back, quarantine, escalate]")
    missing = {"roll back", "escalate"} - set(ladder)  # the levels the planner proposes
    if missing:
        raise ValueError(f"ladder must include {', '.join(sorted(missing))}")
    attempts = cfg.get("max_verify_attempts", 2)
    if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 1:
        raise ValueError(f"max_verify_attempts must be a whole number of at least 1, e.g. 2 (got {attempts!r})")
    autorun = cfg.get("agent_autorun", "off")
    autorun = "off" if autorun is False else autorun  # YAML reads a bare off as false
    if autorun not in ("off", "rules", "model"):
        raise ValueError(f"agent_autorun must be off, rules or model (got {autorun!r})")
    return SafetyPolicy(cfg["emergency_pattern"], minutes, cfg["automation_principals"], level, radius,
                        {r: tuple(map(str, k)) for r, k in repos.items()}, tuple(map(str, ladder)),
                        tuple(map(str, approvers)), attempts, autorun)


def load_env_file(path: str | Path = ".env") -> None:
    """KEY=VALUE lines from the git-ignored .env into the environment; a variable already set always wins."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() and not key.lstrip().startswith("#"):
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
