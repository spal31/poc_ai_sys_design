"""POST /api/v1/ingestion/webhooks/{source}

Status codes: 202 accepted | 400 malformed payload | 404 unsupported source | 413 body too large |
422 business-rule violation | 503 storage failure (safe to retry the same payload).
Error bodies list field paths and rule codes only, never payload values.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from adapters import PayloadValidationError, UnknownSourceError
from core.config import IngestionSettings
from core.dependencies import get_ingestion_service, get_settings
from services.errors import BusinessValidationError, PersistenceError
from services.ingestion_service import IngestionService

router = APIRouter(prefix="/api/v1/ingestion", tags=["ingestion"])


class IngestedIncidentOut(BaseModel):
    incident_id: str
    outcome: str


class IngestionAccepted(BaseModel):
    source: str
    accepted: int
    incidents: list[IngestedIncidentOut]


def _error(status: int, code: str, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code, "message": message, **extra})


@router.post("/webhooks/{source}", status_code=202, response_model=IngestionAccepted)
async def receive_webhook(
    source: str,
    request: Request,
    service: Annotated[IngestionService, Depends(get_ingestion_service)],
    settings: Annotated[IngestionSettings, Depends(get_settings)],
) -> Any:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > settings.max_payload_bytes:
        return _error(413, "payload_too_large", "request body exceeds the size limit")
    body = await request.body()
    if len(body) > settings.max_payload_bytes:
        return _error(413, "payload_too_large", "request body exceeds the size limit")
    try:
        result = await run_in_threadpool(service.ingest, source, body)
    except UnknownSourceError:
        return _error(404, "unsupported_source", "no adapter is registered for this source")
    except PayloadValidationError as exc:
        errors = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors]
        return _error(400, "invalid_payload", "payload could not be parsed", errors=errors)
    except BusinessValidationError as exc:
        violations = [
            {"index": v.index, "field": v.field, "code": v.code, "message": v.message}
            for v in exc.violations
        ]
        return _error(422, "business_validation_failed", "payload violates business rules", violations=violations)
    except PersistenceError:
        return _error(503, "storage_unavailable", "incidents could not be stored, retry later")
    return IngestionAccepted(
        source=result.source.value,
        accepted=len(result.incidents),
        incidents=[IngestedIncidentOut(incident_id=i.incident_id, outcome=i.outcome.value) for i in result.incidents],
    )
