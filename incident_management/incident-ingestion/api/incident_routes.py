"""GET /api/v1/incidents/{incident_id} and GET /api/v1/incidents (filter + paginate).

Status codes: 200 | 404 unknown incident | 422 bad query parameter | 503 storage failure.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel

from core.dependencies import get_incident_service
from repositories.incident_repository import MAX_PAGE_SIZE, IncidentQuery
from schemas.canonical import AlertSource, CanonicalIncident, IncidentStatus, Priority, Severity
from services.errors import IncidentNotFoundError, PersistenceError
from services.incident_service import IncidentService

router = APIRouter(prefix="/api/v1/incidents", tags=["incidents"])
Service = Annotated[IncidentService, Depends(get_incident_service)]


class IncidentList(BaseModel):
    items: list[CanonicalIncident]
    total: int
    limit: int
    offset: int


def _storage_down() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"error": "storage_unavailable", "message": "incidents could not be read, retry later"},
    )


@router.get("", response_model=IncidentList)
async def list_incidents(
    service: Service,
    status: IncidentStatus | None = None,
    severity: Severity | None = None,
    priority: Priority | None = None,
    svc: Annotated[str | None, Query(alias="service", max_length=200)] = None,
    team: Annotated[str | None, Query(max_length=200)] = None,
    environment: Annotated[str | None, Query(max_length=50)] = None,
    source: AlertSource | None = None,
    started_after: AwareDatetime | None = None,
    started_before: AwareDatetime | None = None,
    q: Annotated[str | None, Query(max_length=200, description="substring of alert name or title")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Any:
    try:
        query = IncidentQuery(
            status=status, severity=severity, priority=priority, service=svc, team=team,
            environment=environment, source=source, started_after=started_after,
            started_before=started_before, text=q, limit=limit, offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    try:
        page = await run_in_threadpool(service.search, query)
    except PersistenceError:
        return _storage_down()
    return IncidentList(items=list(page.items), total=page.total, limit=page.limit, offset=page.offset)


@router.get("/{incident_id}", response_model=CanonicalIncident)
async def get_incident(incident_id: str, service: Service) -> Any:
    try:
        return await run_in_threadpool(service.get, incident_id)
    except IncidentNotFoundError:
        raise HTTPException(status_code=404, detail="incident not found") from None
    except PersistenceError:
        return _storage_down()
