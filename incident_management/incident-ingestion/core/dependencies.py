"""FastAPI dependency providers. Services live on ``app.state`` (set in ``main.create_app``), so tests swap
them for fakes with no monkeypatching."""

from __future__ import annotations

from fastapi import Request

from core.config import IngestionSettings
from services.incident_service import IncidentService
from services.ingestion_service import IngestionService


def get_ingestion_service(request: Request) -> IngestionService:
    return request.app.state.ingestion_service


def get_incident_service(request: Request) -> IncidentService:
    return request.app.state.incident_service


def get_settings(request: Request) -> IngestionSettings:
    return request.app.state.settings
