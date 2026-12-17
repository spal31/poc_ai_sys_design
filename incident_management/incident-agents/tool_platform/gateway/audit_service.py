"""Audit trail for every tool call, successful or not."""

from collections import deque
from typing import Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict


class AuditEvent(BaseModel):
    """Identifiers and outcomes only. Never arguments' values or raw results."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    at: AwareDatetime
    tool_id: str
    tool_version: str | None
    agent_id: str
    incident_id: str
    execution_id: str
    correlation_id: str
    authorization: Literal["allowed", "denied", "not_evaluated"]
    outcome: Literal["attempted", "success", "error"]
    error_code: str | None
    duration_ms: int
    result_chars: int
    argument_names: tuple[str, ...]
    injection_suspected: bool
    approval_id: str | None = None
    plan_hash: str | None = None


class AuditService(Protocol):
    async def record(self, event: AuditEvent) -> None: ...


MAX_IN_MEMORY_EVENTS = 10_000


class InMemoryAuditService:
    """Ring buffer for the POC. A durable sink must replace it before long-running use."""

    def __init__(self, max_events: int = MAX_IN_MEMORY_EVENTS) -> None:
        self.events: deque[AuditEvent] = deque(maxlen=max_events)

    async def record(self, event: AuditEvent) -> None:
        self.events.append(event)
