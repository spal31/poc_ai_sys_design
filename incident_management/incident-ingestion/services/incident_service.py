"""Read side: fetch one incident or search with filters and pagination."""

from __future__ import annotations

from dataclasses import dataclass

from repositories.incident_repository import IncidentQuery, IncidentRepository
from schemas.canonical import CanonicalIncident
from services.errors import IncidentNotFoundError, PersistenceError


@dataclass(frozen=True, slots=True)
class IncidentPage:
    items: tuple[CanonicalIncident, ...]
    total: int
    limit: int
    offset: int


class IncidentService:
    def __init__(self, repository: IncidentRepository) -> None:
        self._repository = repository

    def get(self, incident_id: str) -> CanonicalIncident:
        try:
            incident = self._repository.get(incident_id)
        except Exception as exc:
            raise PersistenceError(type(exc).__name__) from None
        if incident is None:
            raise IncidentNotFoundError(incident_id)
        return incident

    def search(self, query: IncidentQuery) -> IncidentPage:
        try:
            items, total = self._repository.search(query)
        except Exception as exc:
            raise PersistenceError(type(exc).__name__) from None
        return IncidentPage(tuple(items), total, query.limit, query.offset)
