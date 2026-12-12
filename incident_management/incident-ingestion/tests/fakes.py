"""In-memory stand-ins for storage, mirroring PostgresIncidentRepository's rules."""

from __future__ import annotations

from collections.abc import Sequence

from messaging.events import EventEnvelope
from repositories.incident_repository import IncidentQuery, SaveOutcome
from schemas.canonical import CanonicalIncident, IncidentStatus


class InMemoryIncidentRepository:
    def __init__(self) -> None:
        self.incidents: dict[str, CanonicalIncident] = {}
        self.outbox: dict[object, EventEnvelope] = {}
        self.fail_with: Exception | None = None
        self.save_calls = 0

    def save_batch(self, items: Sequence[tuple[CanonicalIncident, EventEnvelope]]) -> list[SaveOutcome]:
        self.save_calls += 1
        if self.fail_with:
            raise self.fail_with
        outcomes = []
        for incident, envelope in items:
            if envelope.event_id in self.outbox:
                outcomes.append(SaveOutcome.DUPLICATE)
                continue
            self.outbox[envelope.event_id] = envelope
            old = self.incidents.get(incident.incident_id)
            if old is None:
                self.incidents[incident.incident_id] = incident
                outcomes.append(SaveOutcome.CREATED)
            elif old.status is IncidentStatus.RESOLVED:
                outcomes.append(SaveOutcome.UNCHANGED)
            else:
                started = min(old.started_at, incident.started_at)
                self.incidents[incident.incident_id] = incident.model_copy(update={"started_at": started})
                outcomes.append(SaveOutcome.UPDATED)
        return outcomes

    def get(self, incident_id: str) -> CanonicalIncident | None:
        if self.fail_with:
            raise self.fail_with
        return self.incidents.get(incident_id)

    def search(self, query: IncidentQuery) -> tuple[list[CanonicalIncident], int]:
        if self.fail_with:
            raise self.fail_with

        def match(i: CanonicalIncident) -> bool:
            return (
                (query.status is None or i.status is query.status)
                and (query.severity is None or i.severity is query.severity)
                and (query.priority is None or i.priority is query.priority)
                and (query.service is None or i.service == query.service.lower())
                and (query.team is None or i.team == query.team.lower())
                and (query.environment is None or i.environment == query.environment.lower())
                and (query.source is None or i.source is query.source)
                and (query.started_after is None or i.started_at >= query.started_after)
                and (query.started_before is None or i.started_at <= query.started_before)
                and (not query.text or query.text.lower() in f"{i.alert_name} {i.title}".lower())
            )

        hits = sorted((i for i in self.incidents.values() if match(i)), key=lambda i: (-i.started_at.timestamp(), i.incident_id))
        return hits[query.offset : query.offset + query.limit], len(hits)
