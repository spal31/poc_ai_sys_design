"""Base models and helpers shared by tool modules."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from contracts.evidence import EvidenceSource, UntrustedEvidence
from contracts.evidence import MAX_EVIDENCE_CHARS
from guardrails.inventory import ServiceInventory
from guardrails.redaction import redact_text
from memory.errors import MemoryUnavailableError
from tool_platform.adapters.evidence_ids import make_evidence_id
from tool_platform.gateway.errors import DependencyUnavailableError, InvalidArgumentsError
from tool_platform.registry.tool_metadata import RiskLevel, ToolCategory, ToolMetadata


class ToolInput(BaseModel):
    """Tool arguments. Unknown fields are rejected so an LLM cannot smuggle identity or scope."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolOutput(BaseModel):
    """Tool result. `evidence` is registered in the evidence ledger by the gateway."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence: list[UntrustedEvidence] = Field(default_factory=list)


def require_service(inventory: ServiceInventory, service: str) -> None:
    if not inventory.has_service(service):
        raise InvalidArgumentsError("Unknown service.")


def evidence_for(
    *, prefix: str, incident_id: str, source: EvidenceSource, content: str, timestamp: datetime,
    key_parts: tuple[object, ...],
) -> UntrustedEvidence:
    return UntrustedEvidence(
        evidence_id=make_evidence_id(prefix, incident_id, *key_parts),
        incident_id=incident_id,
        source=source,
        content=redact_text(content)[:MAX_EVIDENCE_CHARS],  # redact first: truncation can split a secret
        timestamp=timestamp,
    )


@contextmanager
def dependency_guard() -> Iterator[None]:
    """Translate store outages into a retryable, non-leaky tool error."""
    try:
        yield
    except MemoryUnavailableError as err:
        raise DependencyUnavailableError("A required data store is unavailable.") from err


def tool_metadata(
    tool_id: str,
    description: str,
    *,
    category: ToolCategory,
    allowed_agents: tuple[str, ...],
    environments: tuple[str, ...],
    max_results: int = 100,
    risk_level: RiskLevel = RiskLevel.LOW,
    read_only: bool = True,
) -> ToolMetadata:
    return ToolMetadata(
        tool_id=tool_id,
        name=tool_id,
        description=description,
        category=category,
        allowed_agents=allowed_agents,
        risk_level=risk_level,
        read_only=read_only,
        allowed_environments=environments,
        max_results=max_results,
    )
