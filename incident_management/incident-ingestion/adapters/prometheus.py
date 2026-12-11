"""Prometheus Alertmanager webhook -> CanonicalIncident (one per alert in the batch)."""

from __future__ import annotations

import hashlib
from datetime import datetime

from adapters.base import AlertAdapter
from schemas.canonical import (
    AlertSource,
    CanonicalIncident,
    IncidentStatus,
    Severity,
    make_incident_id,
)
from schemas.prometheus import AlertmanagerAlert, AlertmanagerWebhook

# Alertmanager encodes "no end time" as Go's zero time.
_ZERO_TIME_YEAR = 1


class PrometheusAdapter(AlertAdapter[AlertmanagerWebhook]):
    source = AlertSource.PROMETHEUS
    raw_model = AlertmanagerWebhook

    def normalize(self, raw: AlertmanagerWebhook) -> list[CanonicalIncident]:
        received_at = self.now()
        return [self._to_incident(alert, received_at) for alert in raw.alerts]

    def _to_incident(self, alert: AlertmanagerAlert, received_at: datetime) -> CanonicalIncident:
        labels, annotations = alert.labels, alert.annotations
        alert_name = labels["alertname"]
        source_alert_id = alert.fingerprint or _fingerprint(labels)
        status = IncidentStatus(alert.status)
        return CanonicalIncident(
            # startsAt is constant across one episode's notifications and changes when the alert re-fires.
            incident_id=make_incident_id(self.source, source_alert_id, alert.starts_at.isoformat()),
            source=self.source,
            source_alert_id=source_alert_id,
            alert_name=alert_name,
            title=_first(annotations, "summary", "title") or alert_name,
            description=_first(annotations, "description", "message"),
            severity=Severity.from_label(labels.get("severity")),
            status=status,
            service=_first(labels, "service", "job"),
            team=_first(labels, "team"),
            started_at=alert.starts_at,
            # For firing alerts endsAt is either the zero time or a provisional expiry, not a real end.
            ended_at=_end_time(alert.ends_at) if status is IncidentStatus.RESOLVED else None,
            runbook_url=_first(annotations, "runbook_url", "runbook"),
            labels=dict(labels),
            annotations=dict(annotations),
            generator_url=alert.generator_url or None,
            received_at=received_at,
        )


def _first(values: dict[str, str], *keys: str) -> str | None:
    for key in keys:
        value = values.get(key, "").strip()
        if value:
            return value
    return None


def _end_time(value: datetime | None) -> datetime | None:
    if value is None or value.year == _ZERO_TIME_YEAR:
        return None
    return value


def _fingerprint(labels: dict[str, str]) -> str:
    """Fallback when Alertmanager omits ``fingerprint``: stable hash of the sorted label set."""
    canonical = "\x1f".join(f"{k}={v}" for k, v in sorted(labels.items()))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]
