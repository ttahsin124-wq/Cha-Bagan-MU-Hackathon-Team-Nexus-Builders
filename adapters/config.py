"""Reads config/slo.yaml into core.model.SloPolicy.

Judges edit this file live, so every mistake becomes a clear ValueError (shown on the page as
CONFIG_INVALID). Only a service that is not in the file raises KeyError (shown as NOT_FOUND).
"""
import re
from pathlib import Path

import yaml

from core.model import SloPolicy, Tier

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


def load_policy(service: str, path: str | Path = "config/slo.yaml") -> SloPolicy:
    try:
        cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" near line {mark.line + 1}" if mark else ""
        raise ValueError(f"the file is not valid YAML{where}; check indentation and colons") from None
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
