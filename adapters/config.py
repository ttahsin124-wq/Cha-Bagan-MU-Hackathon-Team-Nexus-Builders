"""Reads config/slo.yaml into core.model.SloPolicy."""
from pathlib import Path

import yaml

from core.model import SloPolicy, Tier

_UNITS = {"m": 60, "h": 3600, "d": 86400}


def _seconds(text: str) -> int:
    return int(text[:-1]) * _UNITS[text[-1]]


def load_policy(service: str, path: str | Path = "config/slo.yaml") -> SloPolicy:
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if service not in cfg["services"]:
        raise KeyError(f"unknown service: {service}")  # never map to a nearby name
    s = cfg["services"][service]
    return SloPolicy(
        service=service,
        objective=float(s["objective"]),
        window_days=int(s["window_days"]),
        exclusions=tuple(s["exclusions"]),
        tiers=tuple(Tier(t["name"], _seconds(t["long"]), _seconds(t["short"]), float(t["threshold"]))
                    for t in cfg["ladder"]),
        assume_clean_history=bool(s["assume_clean_history"]),
    )
