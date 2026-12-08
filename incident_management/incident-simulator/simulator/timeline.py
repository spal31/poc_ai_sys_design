"""Simulation clock: a healthy baseline, a degradation ramp, then the incident."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

BASELINE, RAMP, INCIDENT = "baseline", "ramp", "incident"


@dataclass(frozen=True)
class Timeline:
    start: datetime
    duration: timedelta
    baseline: timedelta
    ramp: timedelta
    step: timedelta

    def __post_init__(self):
        if self.start.tzinfo is None:
            raise ValueError("start must be timezone-aware")
        if self.step <= timedelta(0):
            raise ValueError("step must be positive")
        if self.baseline <= timedelta(0):
            raise ValueError("baseline must be positive")
        if self.ramp < timedelta(0):
            raise ValueError("ramp must not be negative")
        if self.baseline + self.ramp >= self.duration:
            raise ValueError(
                f"duration ({self.duration}) must be longer than baseline + ramp "
                f"({self.baseline + self.ramp}) so the incident phase is non-empty"
            )

    @property
    def ramp_start(self) -> datetime:
        return self.start + self.baseline

    @property
    def incident_start(self) -> datetime:
        return self.ramp_start + self.ramp

    @property
    def end(self) -> datetime:
        return self.start + self.duration

    def ticks(self) -> list[datetime]:
        n = int(self.duration / self.step)
        return [self.start + i * self.step for i in range(n)]

    def phase(self, t: datetime) -> str:
        if t < self.ramp_start:
            return BASELINE
        if t < self.incident_start:
            return RAMP
        return INCIDENT

    def progress(self, t: datetime) -> float:
        """0.0 during baseline, rising through the ramp, 1.0 once the incident is in full effect."""
        if t < self.ramp_start:
            return 0.0
        if t >= self.incident_start:
            return 1.0
        return (t - self.ramp_start) / self.ramp

    def to_dict(self) -> dict:
        return {
            "start": iso(self.start),
            "ramp_start": iso(self.ramp_start),
            "incident_start": iso(self.incident_start),
            "end": iso(self.end),
            "step_seconds": int(self.step.total_seconds()),
            "phases": {
                BASELINE: [iso(self.start), iso(self.ramp_start)],
                RAMP: [iso(self.ramp_start), iso(self.incident_start)],
                INCIDENT: [iso(self.incident_start), iso(self.end)],
            },
        }


def iso(t: datetime, millis: bool = False) -> str:
    t = t.astimezone(timezone.utc)
    if millis:
        return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t
