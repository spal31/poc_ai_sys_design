"""FastAPI application factory.

Run: ``uvicorn main:create_app --factory --port 8000`` from ``incident-ingestion/`` (needs ``docker compose up -d postgres``).
Tests call ``create_app(ingestion_service=..., incident_service=...)`` with fakes, so no database is touched.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from api import incident_routes, webhook_routes
from core.config import IngestionSettings, PostgresSettings, _bool
from services.enrichment_service import EnrichmentService
from services.incident_service import IncidentService
from services.ingestion_service import IngestionService
from services.normalization_service import NormalizationService
from services.validation_service import ValidationService


def create_app(
    *,
    ingestion_service: IngestionService | None = None,
    incident_service: IncidentService | None = None,
    settings: IngestionSettings | None = None,
) -> FastAPI:
    settings = settings or IngestionSettings.from_env()
    owned_repo = None
    if ingestion_service is None or incident_service is None:
        from repositories.incident_repository import PostgresIncidentRepository

        owned_repo = PostgresIncidentRepository(PostgresSettings.from_env())
        ingestion_service = ingestion_service or IngestionService(
            owned_repo,
            validation=ValidationService(settings),
            normalization=NormalizationService(),
            enrichment=EnrichmentService(settings),
        )
        incident_service = incident_service or IncidentService(owned_repo)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if owned_repo is not None:
            if _bool(os.environ, "INGEST_CREATE_SCHEMA", True):
                owned_repo.create_schema()
        yield
        if owned_repo is not None:
            owned_repo.close()

    app = FastAPI(title="incident-ingestion", version="1", lifespan=lifespan)
    app.state.ingestion_service = ingestion_service
    app.state.incident_service = incident_service
    app.state.settings = settings
    app.include_router(webhook_routes.router)
    app.include_router(incident_routes.router)

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app

