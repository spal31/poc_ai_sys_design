"""Incident input guardrail: validate a payload before it enters the graph."""

import json
from collections.abc import Awaitable, Callable, Mapping
from datetime import timedelta
from typing import Any

from pydantic import ValidationError

from contracts.incident import IncidentMetadata
from guardrails.errors import InputRejected
from guardrails.inventory import ServiceInventory


class IncidentInputGuardrail:
    def __init__(
        self,
        inventory: ServiceInventory,
        *,
        incident_exists: Callable[[str], Awaitable[bool]],
        max_payload_bytes: int,
        max_window: timedelta,
    ) -> None:
        self._inventory = inventory
        self._incident_exists = incident_exists
        self._max_payload_bytes = max_payload_bytes
        self._max_window = max_window

    async def validate(self, payload: Mapping[str, Any]) -> IncidentMetadata:
        if len(json.dumps(payload, default=str)) > self._max_payload_bytes:
            raise InputRejected("payload_too_large", "Incident payload exceeds the size limit.")
        try:
            incident = IncidentMetadata.model_validate(payload)
        except ValidationError as err:
            fields = sorted({".".join(str(part) for part in e["loc"]) for e in err.errors()})
            raise InputRejected(
                "invalid_schema", f"Invalid incident fields: {', '.join(fields)}."
            ) from err
        if not self._inventory.has_service(incident.service):
            raise InputRejected("unknown_service", "Incident references an unknown service.")
        if not self._inventory.has_environment(incident.environment):
            raise InputRejected("unknown_environment", "Incident references an unknown environment.")
        if incident.window_end - incident.window_start > self._max_window:
            raise InputRejected("window_too_large", "Investigation window exceeds the limit.")
        if await self._incident_exists(incident.incident_id):
            raise InputRejected("duplicate_incident", "Incident already exists.")
        return incident
