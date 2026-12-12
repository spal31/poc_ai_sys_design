"""Business-rule validation beyond Pydantic's structural checks.

Runs on parsed ``CanonicalIncident``s and reports *every* violation of the batch in one
``BusinessValidationError``. "Now" is each incident's ``received_at``, which is stamped by the adapter's
injected clock, so results are deterministic in tests. Messages never echo payload values.

Staleness applies only to resolved incidents (by ``ended_at``). A firing alert that Alertmanager re-sends
every ``repeat_interval`` legitimately carries an old ``startsAt``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta

from core.config import IngestionSettings
from schemas.canonical import CanonicalIncident, IncidentStatus, Severity
from services.errors import BusinessValidationError, Violation
from services.normalization_service import canonical_environment, environment_from_labels


class ValidationService:
    def __init__(self, settings: IngestionSettings | None = None) -> None:
        self._settings = settings or IngestionSettings()
        self._skew = timedelta(seconds=self._settings.max_future_skew_seconds)
        self._max_age = timedelta(seconds=self._settings.max_resolved_age_seconds)

    def validate(self, incidents: Sequence[CanonicalIncident]) -> None:
        """Raise ``BusinessValidationError`` listing all violations; return ``None`` if every incident passes."""
        violations: list[Violation] = []
        if not incidents:
            violations.append(Violation(0, "alerts", "empty_payload", "payload contains no alerts"))
        for index, incident in enumerate(incidents):
            violations.extend(self._check(index, incident))
        if violations:
            raise BusinessValidationError(violations)

    def _check(self, index: int, incident: CanonicalIncident) -> list[Violation]:
        out: list[Violation] = []

        def fail(field: str, code: str, message: str) -> None:
            out.append(Violation(index, field, code, message))

        if not (incident.service or "").strip():
            fail("service", "missing_service", "service name is required (label 'service'/'job' or tag 'service:')")

        raw_env = environment_from_labels(incident.labels)
        if raw_env is not None and canonical_environment(raw_env) is None:
            fail("environment", "invalid_environment", "environment is not one of production, staging, development, test")
        elif raw_env is None and canonical_environment(self._settings.default_environment) is None:
            fail("environment", "missing_environment", "no environment label and no valid default configured")

        if incident.severity is Severity.UNKNOWN:
            fail("severity", "unsupported_severity", "severity must be one of critical, high/error, warning, info")

        if not incident.source_alert_id.strip():
            fail("source_alert_id", "missing_source_event_id", "source event id is required")

        if incident.started_at - incident.received_at > self._skew:
            fail("started_at", "future_timestamp", f"started_at is more than {self._skew.total_seconds():.0f}s in the future")
        if incident.ended_at is not None:
            if incident.ended_at - incident.received_at > self._skew:
                fail("ended_at", "future_timestamp", f"ended_at is more than {self._skew.total_seconds():.0f}s in the future")
            elif (
                incident.status is IncidentStatus.RESOLVED
                and incident.received_at - incident.ended_at > self._max_age
            ):
                fail("ended_at", "stale_event", f"resolved event is older than {self._max_age.total_seconds():.0f}s")

        has_evidence = bool(
            (incident.description or "").strip()
            or any(v.strip() for v in incident.annotations.values())
            or incident.generator_url
        )
        if not has_evidence:
            fail("description", "insufficient_evidence", "needs a description, a non-empty annotation or a generator URL")
        return out
