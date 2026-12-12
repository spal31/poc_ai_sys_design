"""Domain errors of the service layer. Messages never contain payload values (RULES §4.2)."""

from __future__ import annotations

from dataclasses import dataclass


class IngestionError(Exception):
    """Base class for service-layer errors."""


@dataclass(frozen=True, slots=True)
class Violation:
    """One failed business rule. ``index`` is the position of the alert in the payload batch."""

    index: int
    field: str
    code: str
    message: str


class BusinessValidationError(IngestionError):
    """The payload parsed, but one or more alerts break a business rule. Lists every violation."""

    def __init__(self, violations: list[Violation]) -> None:
        self.violations = violations
        details = "; ".join(f"[{v.index}] {v.field}: {v.message}" for v in violations)
        super().__init__(f"{len(violations)} business rule violation(s): {details}")


class PersistenceError(IngestionError):
    """Storage failed. Nothing was committed, so the caller may retry the same payload."""


class IncidentNotFoundError(IngestionError):
    def __init__(self, incident_id: str) -> None:
        self.incident_id = incident_id
        super().__init__("incident not found")
