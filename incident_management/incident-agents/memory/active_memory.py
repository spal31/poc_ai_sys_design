"""In-memory ActiveMemoryStore that mirrors the Redis key design and TTL behavior.

Values are serialized to JSON strings so behavior matches a real Redis store.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from contracts.findings import AgentFinding
from contracts.incident import IncidentMetadata, IncidentStatus
from contracts.rca import RcaReport
from memory import keys
from memory.errors import CapacityExceededError, VersionConflictError
from memory.schemas import IncidentEvent, VersionedText

MAX_EVENTS = 1000
MAX_FINDINGS = 500


@dataclass
class _Entry:
    value: Any
    expires_at: datetime


class InMemoryActiveMemory:
    def __init__(
        self,
        *,
        clock: Callable[[], datetime],
        incident_ttl: timedelta,
        scratchpad_ttl: timedelta,
    ) -> None:
        self._clock = clock
        self._incident_ttl = incident_ttl
        self._scratchpad_ttl = scratchpad_ttl
        self._entries: dict[str, _Entry] = {}
        self._event_sequence: dict[str, int] = {}

    # -- storage primitives -------------------------------------------------
    def _read(self, key: str) -> Any:  # noqa: ANN401 - internal raw store value
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry.expires_at <= self._clock():
            del self._entries[key]
            return None
        return entry.value

    def _write(self, key: str, value: Any, *, scratchpad: bool = False) -> None:  # noqa: ANN401
        ttl = self._scratchpad_ttl if scratchpad else self._incident_ttl
        self._entries[key] = _Entry(value, self._clock() + ttl)

    def _hash(self, key: str, *, scratchpad: bool = False) -> dict[str, str]:
        value = self._read(key)
        if value is None:
            value = {}
        self._write(key, value, scratchpad=scratchpad)  # create or refresh TTL
        return value  # type: ignore[no-any-return]

    # -- metadata and sections ---------------------------------------------
    async def put_metadata(self, metadata: IncidentMetadata) -> None:
        self._write(keys.metadata_key(metadata.incident_id), metadata.model_dump_json())

    async def get_metadata(self, incident_id: str) -> IncidentMetadata | None:
        raw = self._read(keys.metadata_key(incident_id))
        return None if raw is None else IncidentMetadata.model_validate_json(raw)

    async def put_section(self, incident_id: str, section: str, data: dict[str, Any]) -> None:
        if section not in keys.SECTIONS:
            raise ValueError(f"unknown section: {section}")
        self._write(keys.section_key(incident_id, section), json.dumps(data, default=str))

    async def get_section(self, incident_id: str, section: str) -> dict[str, Any] | None:
        if section not in keys.SECTIONS:
            raise ValueError(f"unknown section: {section}")
        raw = self._read(keys.section_key(incident_id, section))
        return None if raw is None else json.loads(raw)  # type: ignore[no-any-return]

    # -- findings -----------------------------------------------------------
    async def put_finding(self, finding: AgentFinding) -> AgentFinding:
        table = self._hash(keys.findings_key(finding.incident_id))
        existing = table.get(finding.finding_id)
        if existing is not None:
            stored = AgentFinding.model_validate_json(existing)
            if stored != finding:
                raise VersionConflictError("A different finding already exists with this id.")
            return stored
        if len(table) >= MAX_FINDINGS:
            raise CapacityExceededError("Finding limit reached for this incident.")
        table[finding.finding_id] = finding.model_dump_json()
        return finding

    async def list_findings(self, incident_id: str) -> list[AgentFinding]:
        table = self._read(keys.findings_key(incident_id)) or {}
        findings = [AgentFinding.model_validate_json(raw) for raw in table.values()]
        return sorted(findings, key=lambda f: (f.created_at, f.finding_id))

    # -- summaries with optimistic concurrency -----------------------------------
    def _get_versioned(self, key: str) -> VersionedText | None:
        raw = self._read(key)
        return None if raw is None else VersionedText.model_validate_json(raw)

    def _set_versioned(
        self, key: str, text: str, expected_version: int, *, scratchpad: bool
    ) -> VersionedText:
        current = self._get_versioned(key)
        current_version = 0 if current is None else current.version
        if current_version != expected_version:
            raise VersionConflictError("Summary was updated by another writer.")
        updated = VersionedText(text=text, version=current_version + 1)
        self._write(key, updated.model_dump_json(), scratchpad=scratchpad)
        return updated

    async def get_summary(self, incident_id: str) -> VersionedText | None:
        return self._get_versioned(keys.summary_key(incident_id))

    async def set_summary(self, incident_id: str, text: str, expected_version: int) -> VersionedText:
        return self._set_versioned(
            keys.summary_key(incident_id), text, expected_version, scratchpad=False
        )

    async def get_agent_summary(self, agent_id: str, incident_id: str) -> VersionedText | None:
        return self._get_versioned(keys.agent_summary_key(agent_id, incident_id))

    async def set_agent_summary(
        self, agent_id: str, incident_id: str, text: str, expected_version: int
    ) -> VersionedText:
        return self._set_versioned(
            keys.agent_summary_key(agent_id, incident_id), text, expected_version, scratchpad=True
        )

    # -- events (stream) ----------------------------------------------------------
    async def append_event(self, incident_id: str, event_type: str, data: dict[str, Any]) -> None:
        key = keys.events_key(incident_id)
        stream: list[str] = self._read(key) or []
        sequence = self._event_sequence.get(incident_id, 0) + 1
        self._event_sequence[incident_id] = sequence
        event = IncidentEvent(
            sequence=sequence,
            event_type=event_type,
            data=data,
            at=self._clock(),
        )
        stream.append(event.model_dump_json())
        del stream[:-MAX_EVENTS]  # XADD MAXLEN semantics
        self._write(key, stream)

    async def list_events(self, incident_id: str, limit: int) -> list[IncidentEvent]:
        stream: list[str] = self._read(keys.events_key(incident_id)) or []
        return [IncidentEvent.model_validate_json(raw) for raw in stream[-limit:]]

    # -- RCA and lifecycle ----------------------------------------------------------
    async def put_rca(self, rca: RcaReport) -> None:
        self._write(keys.rca_key(rca.incident_id), rca.model_dump_json())

    async def get_rca(self, incident_id: str) -> RcaReport | None:
        raw = self._read(keys.rca_key(incident_id))
        return None if raw is None else RcaReport.model_validate_json(raw)

    async def mark_resolved(self, incident_id: str) -> None:
        """Refresh every incident key so it expires one TTL after resolution."""
        metadata = await self.get_metadata(incident_id)
        if metadata is not None:
            await self.put_metadata(metadata.model_copy(update={"status": IncidentStatus.RESOLVED}))
        prefix = f"incident:{incident_id}:"
        for key in [k for k in self._entries if k.startswith(prefix)]:
            if self._read(key) is not None:
                self._entries[key].expires_at = self._clock() + self._incident_ttl
