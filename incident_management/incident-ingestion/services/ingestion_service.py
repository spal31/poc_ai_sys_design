"""Ingestion orchestrator. Each step is delegated, none is implemented here.

    identify source -> get adapter -> parse -> validate -> normalize -> enrich -> persist + outbox

Only ``IngestionError`` and ``AdapterError`` subclasses escape ``ingest``. The API layer maps them to HTTP.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from adapters import UnknownSourceError, get_adapter
from adapters.base import Clock, Payload, utc_now
from messaging.events import EventEnvelope
from repositories.incident_repository import IncidentRepository, SaveOutcome
from schemas.canonical import AlertSource, CanonicalIncident
from services.enrichment_service import EnrichmentService
from services.errors import PersistenceError
from services.normalization_service import NormalizationService, normalize_source, to_utc_iso
from services.validation_service import ValidationService

logger = logging.getLogger(__name__)

SIGNAL_RECEIVED = "signal.received"
# Fixed namespace so event ids are reproducible across processes.
_EVENT_NAMESPACE = uuid.UUID("5d0f4c0e-6a7b-4c53-9a7e-1f3b7f0f2f11")



class AdapterLike(Protocol):
    def adapt(self, payload: Payload) -> list[CanonicalIncident]: ...


AdapterFactory = Callable[[AlertSource, Clock], AdapterLike]


@dataclass(frozen=True, slots=True)
class IngestedIncident:
    incident_id: str
    outcome: SaveOutcome


@dataclass(frozen=True, slots=True)
class IngestionResult:
    source: AlertSource
    incidents: tuple[IngestedIncident, ...]


def make_event_id(incident: CanonicalIncident) -> uuid.UUID:
    """Deterministic id of the notification ``(incident, status, event time)``.

    A webhook retry or an Alertmanager repeat of the same notification yields the same id, so the outbox
    drops it (``duplicate``). Firing and resolved notifications of one episode get different ids.
    """
    event_time = incident.ended_at or incident.started_at
    return uuid.uuid5(_EVENT_NAMESPACE, f"{incident.incident_id}|{incident.status.value}|{to_utc_iso(event_time)}")


class IngestionService:
    def __init__(
        self,
        repository: IncidentRepository,
        *,
        validation: ValidationService | None = None,
        normalization: NormalizationService | None = None,
        enrichment: EnrichmentService | None = None,
        clock: Clock = utc_now,
        adapter_factory: AdapterFactory | None = None,
    ) -> None:
        self._repository = repository
        self._validation = validation or ValidationService()
        self._normalization = normalization or NormalizationService()
        self._enrichment = enrichment or EnrichmentService()
        self._clock = clock
        self._adapter_factory = adapter_factory or (lambda source, clock: get_adapter(source, clock=clock))

    def ingest(self, source: str, payload: Payload) -> IngestionResult:
        resolved = normalize_source(source)  # 1. identify
        if resolved is None:
            raise UnknownSourceError(source)
        adapter = self._adapter_factory(resolved, self._clock)  # 2. resolve adapter
        incidents = adapter.adapt(payload)  # 3. parse (raises PayloadValidationError)
        self._validation.validate(incidents)  # 4. business rules (raises BusinessValidationError)
        prepared = [self._enrichment.enrich(self._normalization.normalize(i)) for i in incidents]  # 5, 6
        return IngestionResult(resolved, tuple(self._persist(prepared)))  # 7

    def _persist(self, incidents: Sequence[CanonicalIncident]) -> list[IngestedIncident]:
        items = [(i, self._envelope(i)) for i in incidents]
        try:
            outcomes = self._repository.save_batch(items)
        except Exception as exc:
            # Log the class only: driver messages can contain row values.
            logger.error("persisting %d incident(s) failed: %s", len(items), type(exc).__name__)
            raise PersistenceError("could not store incidents") from None
        return [IngestedIncident(i.incident_id, o) for (i, _), o in zip(items, outcomes, strict=True)]

    @staticmethod
    def _envelope(incident: CanonicalIncident) -> EventEnvelope:
        return EventEnvelope(
            event_id=make_event_id(incident),
            event_type=SIGNAL_RECEIVED,
            signal_id=incident.incident_id,
            occurred_at=incident.received_at,
            payload=incident.model_dump(mode="json"),
        )


__all__ = ["IngestedIncident", "IngestionResult", "IngestionService", "make_event_id"]
