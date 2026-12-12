"""Canonical incident model: the only shape that leaves the ingestion module.

Every adapter maps its source-specific payload into ``CanonicalIncident``. Changing a field here is a
contract change for every downstream consumer: bump ``SCHEMA_VERSION`` (see RULES.md).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

SCHEMA_VERSION = "2"


class AlertSource(StrEnum):
    PROMETHEUS = "prometheus"
    ELASTICSEARCH = "elasticsearch"


class IncidentStatus(StrEnum):
    FIRING = "firing"
    RESOLVED = "resolved"


class Priority(StrEnum):
    """Incident priority derived from severity by the normalization service (P1 is most urgent)."""

    P1 = "P1"
    P2 = "P2"
    P3 = "P3"
    P4 = "P4"


class SignalType(StrEnum):
    METRIC = "metric"
    LOG = "log"
    TRACE = "trace"
    EVENT = "event"


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    WARNING = "warning"
    INFO = "info"
    UNKNOWN = "unknown"

    @classmethod
    def from_label(cls, value: str | None) -> Severity:
        """Map a free-form severity label (case-insensitive) to a Severity; unrecognised values become UNKNOWN."""
        if value is None:
            return cls.UNKNOWN
        return _SEVERITY_ALIASES.get(value.strip().lower(), cls.UNKNOWN)


_SEVERITY_ALIASES: dict[str, Severity] = {
    **dict.fromkeys(("critical", "crit", "fatal", "page", "p1", "sev1"), Severity.CRITICAL),
    **dict.fromkeys(("high", "error", "major", "p2", "sev2"), Severity.HIGH),
    **dict.fromkeys(("warning", "warn", "medium", "minor", "p3", "sev3"), Severity.WARNING),
    **dict.fromkeys(("info", "informational", "low", "p4", "sev4"), Severity.INFO),
}


def make_incident_id(source: AlertSource, source_alert_id: str, episode: str | None = None) -> str:
    """Deterministic id for one firing episode of a source alert.

    Firing and resolved notifications of the same episode map to the same id. ``episode`` tells re-fires of the
    same alert apart (e.g. Alertmanager ``startsAt``). Without it, every episode of the alert shares one id.
    """
    key = f"{source.value}:{source_alert_id}" + (f"@{episode}" if episode else "")
    return hashlib.sha256(key.encode()).hexdigest()[:32]


class CanonicalIncident(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = SCHEMA_VERSION
    incident_id: str = Field(min_length=1)
    source: AlertSource
    source_alert_id: str = Field(min_length=1)
    alert_name: str = Field(min_length=1)
    title: str = Field(min_length=1)
    description: str | None = None
    severity: Severity
    priority: Priority | None = None
    status: IncidentStatus
    service: str | None = None
    team: str | None = None
    environment: str | None = None
    resource: str | None = None
    signal_type: SignalType | None = None
    started_at: AwareDatetime
    ended_at: AwareDatetime | None = None
    runbook_url: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    generator_url: str | None = None
    received_at: AwareDatetime

    @field_validator("started_at", "ended_at", "received_at")
    @classmethod
    def _to_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        try:
            return value.astimezone(UTC)
        except OverflowError:
            # e.g. 0001-01-01T00:00+01:00. Raising ValueError lets pydantic report it as a ValidationError.
            raise ValueError("datetime is out of range when converted to UTC") from None

    @model_validator(mode="after")
    def _check_interval(self) -> CanonicalIncident:
        if self.ended_at is not None and self.ended_at < self.started_at:
            raise ValueError("ended_at must not be earlier than started_at")
        if self.ended_at is not None and self.status is not IncidentStatus.RESOLVED:
            raise ValueError("ended_at may only be set on resolved incidents")
        return self
