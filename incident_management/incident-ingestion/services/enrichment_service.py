"""Adds contextual metadata the source didn't supply: environment, and team / runbook from a service catalog.

The catalog is injected (empty by default). Fields the source did set are never overwritten.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from core.config import IngestionSettings
from schemas.canonical import CanonicalIncident
from services.normalization_service import canonical_environment, environment_from_labels


@dataclass(frozen=True, slots=True)
class ServiceContext:
    team: str | None = None
    runbook_url: str | None = None


class EnrichmentService:
    def __init__(
        self,
        settings: IngestionSettings | None = None,
        catalog: Mapping[str, ServiceContext] | None = None,
    ) -> None:
        self._default_environment = canonical_environment((settings or IngestionSettings()).default_environment)
        self._catalog = {k.strip().lower(): v for k, v in (catalog or {}).items()}

    def enrich(self, incident: CanonicalIncident) -> CanonicalIncident:
        environment = canonical_environment(environment_from_labels(incident.labels)) or self._default_environment
        context = self._catalog.get(incident.service or "", ServiceContext())
        return incident.model_copy(
            update={
                "environment": environment,
                "team": incident.team or context.team,
                "runbook_url": incident.runbook_url or context.runbook_url,
            }
        )
