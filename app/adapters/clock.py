"""Clock adapters. CLOCK=fixture (default): "now" is the end of the scenario's observed window, so the same data
always gives the same decision. CLOCK=system: the wall clock, for live telemetry."""
from datetime import datetime, timezone

from app.core.ports import ObservationStore


class FixtureClock:
    def __init__(self, observations: ObservationStore):
        self.observations = observations

    def now(self, scenario: str) -> datetime:
        return self.observations.window(scenario)[1]


class SystemClock:
    def now(self, scenario: str) -> datetime:
        return datetime.now(timezone.utc)


def make_clock(kind: str, observations: ObservationStore):
    if kind not in ("fixture", "system"):
        raise ValueError(f"CLOCK must be fixture or system (got {kind!r})")
    return FixtureClock(observations) if kind == "fixture" else SystemClock()
