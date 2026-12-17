"""Maps an ingestion event (`EventEnvelope` wire form) to the incident payload the workflow validates.

Pure apart from reading the scenario manifest. It never reads `ground_truth.json`. The envelope contract is
owned by incident-ingestion (`messaging/events.py`); this module parses it as plain JSON and imports nothing
from that service.
"""

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from guardrails import ServiceInventory

SIGNAL_RECEIVED = "signal.received"
SUPPORTED_SCHEMA_VERSION = 1
PRIORITIES = frozenset({"P1", "P2", "P3", "P4"})
SEVERITY_TO_PRIORITY = {"critical": "P1", "high": "P2", "warning": "P3", "info": "P4"}


@dataclass(frozen=True)
class ScenarioTelemetry:
    """Simulator scenario whose sample telemetry stands in for the alert's production telemetry."""

    name: str
    default_service: str


# Alert name -> scenario. Alerts without an entry have no telemetry the agents can read.
ALERT_SCENARIOS: Mapping[str, ScenarioTelemetry] = {
    "DbConnectionPoolExhausted": ScenarioTelemetry("db-pool-exhaustion", "payment-service"),
    "RedisMemoryExhausted": ScenarioTelemetry("redis-memory-exhaustion", "payment-service"),
}


class SignalSkipped(Exception):
    """A valid event that needs no investigation (resolved notification, other event type)."""


class SignalRejected(Exception):
    """An event that cannot be investigated (malformed, unsupported version, no telemetry)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class MappedSignal:
    event_id: uuid.UUID
    incident_id: str
    payload: dict[str, Any]
    telemetry_dir: Path


class SignalMapper:
    def __init__(self, inventory: ServiceInventory, *, simulator_root: Path, environment: str) -> None:
        self._inventory = inventory
        self._sample_root = simulator_root / "sample-output"
        self._environment = environment

    def map(self, raw: bytes | str) -> MappedSignal:
        envelope = self._parse(raw)
        if envelope.get("event_type") != SIGNAL_RECEIVED:
            raise SignalSkipped("event_type")
        incident = envelope.get("payload")
        if not isinstance(incident, dict):
            raise SignalRejected("invalid_payload")
        if incident.get("status") != "firing":
            raise SignalSkipped("not_firing")  # a resolved notification starts no investigation
        incident_id = incident.get("incident_id")
        if not isinstance(incident_id, str) or incident_id != envelope.get("signal_id"):
            raise SignalRejected("invalid_incident_id")
        scenario = ALERT_SCENARIOS.get(str(incident.get("alert_name")))
        if scenario is None:
            raise SignalRejected("no_telemetry")
        directory = self._sample_root / scenario.name
        window_start, window_end = self._window(directory)
        service = incident.get("service")
        if not isinstance(service, str) or not self._inventory.has_service(service):
            service = scenario.default_service  # alert labels may name a host or an unknown service
        payload = {
            "incident_id": incident_id,
            "service": service,
            "severity": self._priority(incident),
            "environment": self._environment,
            "started_at": incident.get("started_at"),
            "window_start": window_start,
            "window_end": window_end,
            "summary": str(incident.get("title") or incident.get("alert_name"))[:2000],
        }
        return MappedSignal(uuid.UUID(str(envelope["event_id"])), incident_id, payload, directory)

    @staticmethod
    def _parse(raw: bytes | str) -> dict[str, Any]:
        try:
            envelope = json.loads(raw)
            if not isinstance(envelope, dict):
                raise ValueError
            if envelope.get("schema_version") != SUPPORTED_SCHEMA_VERSION:
                raise SignalRejected("unsupported_schema_version")
            uuid.UUID(str(envelope.get("event_id")))
        except (ValueError, TypeError):  # JSONDecodeError and bad UUIDs are ValueErrors
            raise SignalRejected("malformed_envelope") from None
        return envelope

    @staticmethod
    def _priority(incident: Mapping[str, Any]) -> str:
        priority = incident.get("priority")
        if priority in PRIORITIES:
            return str(priority)
        return SEVERITY_TO_PRIORITY.get(str(incident.get("severity")), "P3")

    @staticmethod
    def _window(directory: Path) -> tuple[str, str]:
        try:
            timeline = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))["timeline"]
            start, end = timeline["start"], timeline["end"]
            datetime.fromisoformat(start), datetime.fromisoformat(end)
        except (OSError, KeyError, TypeError, ValueError):
            raise SignalRejected("no_telemetry") from None
        return str(start), str(end)
