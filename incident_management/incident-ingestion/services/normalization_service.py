"""Standardization of signal attributes into canonical formats.

Pure functions of the incident: no I/O, no clock. Severity maps to priority as
``critical -> P1``, ``high`` (alias ``error``) ``-> P2``, ``warning -> P3``, ``info -> P4``. Free-form labels
such as ``error``, ``sev2`` or ``warn`` have already been folded into ``Severity`` by the adapters
(``Severity.from_label``), so this service only maps the enum.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime

from schemas.canonical import AlertSource, CanonicalIncident, Priority, Severity, SignalType

SEVERITY_TO_PRIORITY: Mapping[Severity, Priority] = {
    Severity.CRITICAL: Priority.P1,
    Severity.HIGH: Priority.P2,
    Severity.WARNING: Priority.P3,
    Severity.INFO: Priority.P4,
}

SOURCE_ALIASES: Mapping[str, AlertSource] = {
    "prometheus": AlertSource.PROMETHEUS,
    "alertmanager": AlertSource.PROMETHEUS,
    "elasticsearch": AlertSource.ELASTICSEARCH,
    "elastic": AlertSource.ELASTICSEARCH,
    "kibana": AlertSource.ELASTICSEARCH,
}

ENVIRONMENT_ALIASES: Mapping[str, str] = {
    **dict.fromkeys(("production", "prod", "prd", "live"), "production"),
    **dict.fromkeys(("staging", "stage", "stg", "preprod", "pre-prod"), "staging"),
    **dict.fromkeys(("development", "dev"), "development"),
    **dict.fromkeys(("test", "testing", "qa"), "test"),
}
ENVIRONMENT_LABELS = ("environment", "env")

_SIGNAL_TYPE_ALIASES: Mapping[str, SignalType] = {
    **dict.fromkeys(("metric", "metrics"), SignalType.METRIC),
    **dict.fromkeys(("log", "logs"), SignalType.LOG),
    **dict.fromkeys(("trace", "traces", "span", "spans"), SignalType.TRACE),
    **dict.fromkeys(("event", "events"), SignalType.EVENT),
}
_DEFAULT_SIGNAL_TYPE: Mapping[AlertSource, SignalType] = {
    AlertSource.PROMETHEUS: SignalType.METRIC,
    AlertSource.ELASTICSEARCH: SignalType.LOG,
}
SIGNAL_TYPE_LABELS = ("signal_type", "type")
RESOURCE_LABELS = ("resource", "pod", "instance", "host", "hostname", "node", "container")


def normalize_source(value: str | AlertSource) -> AlertSource | None:
    """Canonical ``AlertSource`` for a source name or alias (case-insensitive), or ``None`` if unknown."""
    if isinstance(value, AlertSource):
        return value
    return SOURCE_ALIASES.get(value.strip().lower())


def priority_for(severity: Severity) -> Priority | None:
    """``None`` for ``Severity.UNKNOWN``, which validation rejects before normalization."""
    return SEVERITY_TO_PRIORITY.get(severity)


def canonical_environment(raw: str | None) -> str | None:
    """Canonical environment name for ``raw`` (``prod`` -> ``production``), or ``None`` if blank or unknown."""
    if raw is None:
        return None
    return ENVIRONMENT_ALIASES.get(raw.strip().lower())


def environment_from_labels(labels: Mapping[str, str]) -> str | None:
    """First non-blank environment label value, as written (not canonicalized)."""
    return _first_label(labels, ENVIRONMENT_LABELS)


def to_utc_iso(value: datetime) -> str:
    """ISO-8601 in UTC with a ``Z`` suffix, e.g. ``2026-12-08T10:05:20Z``."""
    if value.tzinfo is None:
        raise ValueError("naive datetime")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _first_label(labels: Mapping[str, str], keys: tuple[str, ...]) -> str | None:
    lowered = {k.strip().lower(): v for k, v in labels.items()}
    for key in keys:
        value = lowered.get(key)
        if value is not None and value.strip():
            return value.strip()
    return None


def _clean(value: str | None, *, lower: bool = False) -> str | None:
    if value is None:
        return None
    value = " ".join(value.split())
    if not value:
        return None
    return value.lower() if lower else value


def normalize_resource(raw: str | None) -> str | None:
    """Lower-case, trim, drop a URL scheme. The port is kept: ``Payment-Service:9103`` -> ``payment-service:9103``."""
    value = _clean(raw, lower=True)
    if value is None:
        return None
    return value.split("://", 1)[-1].rstrip("/") or None


def normalize_signal_type(raw: str | None, source: AlertSource) -> SignalType | None:
    """Alias-fold an explicit type label, else the source's default (Prometheus: metric, Kibana: log)."""
    if raw is not None:
        known = _SIGNAL_TYPE_ALIASES.get(raw.strip().lower())
        if known is not None:
            return known
    return _DEFAULT_SIGNAL_TYPE.get(source)


class NormalizationService:
    def normalize(self, incident: CanonicalIncident) -> CanonicalIncident:
        """Return a copy with trimmed names, UTC datetimes and the derived priority, resource and signal type.

        ``environment`` is not set here: resolving it needs the configured default, so enrichment owns it.
        """
        return incident.model_copy(
            update={
                "alert_name": _clean(incident.alert_name) or incident.alert_name,
                "title": _clean(incident.title) or incident.title,
                "service": _clean(incident.service, lower=True),
                "team": _clean(incident.team, lower=True),
                "started_at": incident.started_at.astimezone(UTC),
                "ended_at": incident.ended_at.astimezone(UTC) if incident.ended_at else None,
                "received_at": incident.received_at.astimezone(UTC),
                "priority": priority_for(incident.severity),
                "resource": normalize_resource(_first_label(incident.labels, RESOURCE_LABELS)),
                "signal_type": normalize_signal_type(
                    _first_label(incident.labels, SIGNAL_TYPE_LABELS), incident.source
                ),
            }
        )
