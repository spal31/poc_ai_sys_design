"""Redis-backed ActiveMemoryStore, reached through Redis Sentinel (high availability).

Same key design and semantics as `InMemoryActiveMemory` (`memory/keys.py`): every key carries a TTL, events
are capped (XADD MAXLEN) and so are findings, and summaries use optimistic concurrency. Operations that must be
atomic (finding insert with cap, summary compare-and-set, event append) run as Lua scripts, so concurrent
workers cannot interleave. Redis is working state only: durable records live in PostgreSQL.

Sentinel gives automatic master failover. The client asks the sentinels for the current master and reconnects
after a failover, so a command that races a failover raises `MemoryUnavailableError` (callers treat that as an
outage, never as "no data") and the next call reaches the new master. Reads go to the master too: a replica can
lag, and a finding or summary version read from a stale replica would break the compare-and-set.
"""

import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

from redis.asyncio import Redis
from redis.asyncio.sentinel import Sentinel
from redis.exceptions import RedisError

from contracts.findings import AgentFinding
from contracts.incident import IncidentMetadata, IncidentStatus
from contracts.rca import RcaReport
from memory import keys
from memory.active_memory import MAX_EVENTS, MAX_FINDINGS
from memory.errors import CapacityExceededError, MemoryUnavailableError, VersionConflictError
from memory.schemas import IncidentEvent, VersionedText

# KEYS[1] findings hash. ARGV: finding_id, json, max_findings, ttl_seconds.
# Returns {status, stored_json}: 1 inserted, 0 already present (stored value returned), 2 table full.
_PUT_FINDING = """
local existing = redis.call('HGET', KEYS[1], ARGV[1])
if existing then
  redis.call('EXPIRE', KEYS[1], ARGV[4])
  return {0, existing}
end
if redis.call('HLEN', KEYS[1]) >= tonumber(ARGV[3]) then
  return {2, ''}
end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
redis.call('EXPIRE', KEYS[1], ARGV[4])
return {1, ARGV[2]}
"""

# KEYS[1] summary hash {version, text}. ARGV: expected_version, text, ttl_seconds.
# Returns the new version, or -1 when the stored version differs from the expected one.
_SET_VERSIONED = """
local current = tonumber(redis.call('HGET', KEYS[1], 'version') or '0')
if current ~= tonumber(ARGV[1]) then
  return -1
end
local updated = current + 1
redis.call('HSET', KEYS[1], 'version', updated, 'text', ARGV[2])
redis.call('EXPIRE', KEYS[1], ARGV[3])
return updated
"""

# KEYS[1] events stream, KEYS[2] sequence counter. ARGV: body_json, max_events, ttl_seconds.
# The sequence is assigned inside the script so it matches stream order. Returns the sequence.
_APPEND_EVENT = """
local sequence = redis.call('INCR', KEYS[2])
redis.call('XADD', KEYS[1], 'MAXLEN', tonumber(ARGV[2]), '*', 'sequence', sequence, 'body', ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[3])
redis.call('EXPIRE', KEYS[2], ARGV[3])
return sequence
"""


class _MappedSentinel(Sentinel):
    """Sentinel that rewrites the master host it is told about.

    Needed when Sentinel advertises an address the client cannot resolve (containers announcing
    `host.docker.internal`, NAT). Failover still works: only the host name is translated, not the discovery.
    """

    def __init__(self, *args: Any, address_map: Mapping[str, str], **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        self._address_map = dict(address_map)

    async def discover_master(self, service_name: str) -> tuple[str, int]:
        host, port = await super().discover_master(service_name)
        return self._address_map.get(host, host), port


def _events_sequence_key(incident_id: str) -> str:
    return f"{keys.events_key(incident_id)}:seq"


def _glob_escape(value: str) -> str:
    return "".join(f"\\{c}" if c in "*?[]\\" else c for c in value)


class RedisActiveMemory:
    """`ActiveMemoryStore` over a Redis master discovered via Sentinel."""

    def __init__(
        self,
        client: Redis,
        *,
        clock: Callable[[], datetime],
        incident_ttl: timedelta,
        scratchpad_ttl: timedelta,
    ) -> None:
        self._redis = client
        self._clock = clock
        self._incident_ttl = int(incident_ttl.total_seconds())
        self._scratchpad_ttl = int(scratchpad_ttl.total_seconds())
        self._put_finding_script = client.register_script(_PUT_FINDING)
        self._set_versioned_script = client.register_script(_SET_VERSIONED)
        self._append_event_script = client.register_script(_APPEND_EVENT)

    @classmethod
    def from_sentinel(
        cls,
        sentinels: Sequence[tuple[str, int]],
        *,
        master_name: str,
        clock: Callable[[], datetime],
        incident_ttl: timedelta,
        scratchpad_ttl: timedelta,
        password: str | None = None,
        sentinel_password: str | None = None,
        socket_timeout: float = 2.0,
        max_connections: int = 20,
        address_map: Mapping[str, str] | None = None,
    ) -> "RedisActiveMemory":
        """Build a store that follows the Sentinel-elected master. No I/O happens until the first command."""
        sentinel = _MappedSentinel(
            list(sentinels),
            address_map=address_map or {},
            socket_timeout=socket_timeout,
            socket_connect_timeout=socket_timeout,
            sentinel_kwargs={
                "password": sentinel_password,
                "socket_timeout": socket_timeout,
                "socket_connect_timeout": socket_timeout,
            },
            password=password,
            decode_responses=True,
            max_connections=max_connections,
        )
        client = sentinel.master_for(master_name, socket_timeout=socket_timeout, decode_responses=True)
        return cls(client, clock=clock, incident_ttl=incident_ttl, scratchpad_ttl=scratchpad_ttl)

    async def aclose(self) -> None:
        await self._redis.aclose()

    @asynccontextmanager
    async def _guard(self) -> AsyncIterator[None]:
        """Turn connection, timeout and Redis errors into `MemoryUnavailableError` (type only, no details:
        the message can embed the host or credentials)."""
        try:
            yield
        except (RedisError, OSError, TimeoutError) as err:
            raise MemoryUnavailableError(f"active memory unavailable ({type(err).__name__})") from err

    async def _set(self, key: str, value: str, *, scratchpad: bool = False) -> None:
        ttl = self._scratchpad_ttl if scratchpad else self._incident_ttl
        async with self._guard():
            await self._redis.set(key, value, ex=ttl)

    async def _get(self, key: str) -> str | None:
        async with self._guard():
            return await self._redis.get(key)  # type: ignore[no-any-return]

    # -- metadata and sections ---------------------------------------------
    async def put_metadata(self, metadata: IncidentMetadata) -> None:
        await self._set(keys.metadata_key(metadata.incident_id), metadata.model_dump_json())

    async def get_metadata(self, incident_id: str) -> IncidentMetadata | None:
        raw = await self._get(keys.metadata_key(incident_id))
        return None if raw is None else IncidentMetadata.model_validate_json(raw)

    async def put_section(self, incident_id: str, section: str, data: dict[str, Any]) -> None:
        if section not in keys.SECTIONS:
            raise ValueError(f"unknown section: {section}")
        await self._set(keys.section_key(incident_id, section), json.dumps(data, default=str))

    async def get_section(self, incident_id: str, section: str) -> dict[str, Any] | None:
        if section not in keys.SECTIONS:
            raise ValueError(f"unknown section: {section}")
        raw = await self._get(keys.section_key(incident_id, section))
        return None if raw is None else json.loads(raw)  # type: ignore[no-any-return]

    # -- findings -----------------------------------------------------------
    async def put_finding(self, finding: AgentFinding) -> AgentFinding:
        async with self._guard():
            status, stored = await self._put_finding_script(
                keys=[keys.findings_key(finding.incident_id)],
                args=[finding.finding_id, finding.model_dump_json(), MAX_FINDINGS, self._incident_ttl],
            )
        if status == 2:
            raise CapacityExceededError("Finding limit reached for this incident.")
        if status == 0:
            existing = AgentFinding.model_validate_json(stored)
            if existing != finding:
                raise VersionConflictError("A different finding already exists with this id.")
            return existing
        return finding

    async def list_findings(self, incident_id: str) -> list[AgentFinding]:
        async with self._guard():
            table = await self._redis.hgetall(keys.findings_key(incident_id))
        findings = [AgentFinding.model_validate_json(raw) for raw in table.values()]
        return sorted(findings, key=lambda f: (f.created_at, f.finding_id))

    # -- summaries with optimistic concurrency -----------------------------------
    async def _get_versioned(self, key: str) -> VersionedText | None:
        async with self._guard():
            fields = await self._redis.hgetall(key)
        if not fields:
            return None
        return VersionedText(text=fields["text"], version=int(fields["version"]))

    async def _set_versioned(
        self, key: str, text: str, expected_version: int, *, scratchpad: bool
    ) -> VersionedText:
        ttl = self._scratchpad_ttl if scratchpad else self._incident_ttl
        VersionedText(text=text, version=expected_version + 1)  # enforce the length bound before any write
        async with self._guard():
            version = await self._set_versioned_script(keys=[key], args=[expected_version, text, ttl])
        if version == -1:
            raise VersionConflictError("Summary was updated by another writer.")
        return VersionedText(text=text, version=int(version))

    async def get_summary(self, incident_id: str) -> VersionedText | None:
        return await self._get_versioned(keys.summary_key(incident_id))

    async def set_summary(self, incident_id: str, text: str, expected_version: int) -> VersionedText:
        return await self._set_versioned(
            keys.summary_key(incident_id), text, expected_version, scratchpad=False
        )

    async def get_agent_summary(self, agent_id: str, incident_id: str) -> VersionedText | None:
        return await self._get_versioned(keys.agent_summary_key(agent_id, incident_id))

    async def set_agent_summary(
        self, agent_id: str, incident_id: str, text: str, expected_version: int
    ) -> VersionedText:
        return await self._set_versioned(
            keys.agent_summary_key(agent_id, incident_id), text, expected_version, scratchpad=True
        )

    # -- events (stream) ----------------------------------------------------------
    async def append_event(self, incident_id: str, event_type: str, data: dict[str, Any]) -> None:
        body = json.dumps(
            {"event_type": event_type, "data": data, "at": self._clock().isoformat()}, default=str
        )
        async with self._guard():
            await self._append_event_script(
                keys=[keys.events_key(incident_id), _events_sequence_key(incident_id)],
                args=[body, MAX_EVENTS, self._incident_ttl],
            )

    async def list_events(self, incident_id: str, limit: int) -> list[IncidentEvent]:
        if limit <= 0:
            return []
        async with self._guard():
            entries = await self._redis.xrevrange(keys.events_key(incident_id), count=limit)
        events = [
            IncidentEvent.model_validate({"sequence": int(fields["sequence"]), **json.loads(fields["body"])})
            for _, fields in entries
        ]
        events.reverse()  # oldest first, like the in-memory store
        return events

    # -- RCA and lifecycle ----------------------------------------------------------
    async def put_rca(self, rca: RcaReport) -> None:
        await self._set(keys.rca_key(rca.incident_id), rca.model_dump_json())

    async def get_rca(self, incident_id: str) -> RcaReport | None:
        raw = await self._get(keys.rca_key(incident_id))
        return None if raw is None else RcaReport.model_validate_json(raw)

    async def mark_resolved(self, incident_id: str) -> None:
        """Refresh every incident key so it expires one TTL after resolution."""
        metadata = await self.get_metadata(incident_id)
        if metadata is not None:
            await self.put_metadata(metadata.model_copy(update={"status": IncidentStatus.RESOLVED}))
        pattern = f"incident:{_glob_escape(incident_id)}:*"
        async with self._guard():
            async for key in self._redis.scan_iter(match=pattern, count=100):
                await self._redis.expire(key, self._incident_ttl)
