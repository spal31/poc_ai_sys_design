"""Context contracts. Context is a bounded, typed selection, never raw telemetry dumps."""

from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class ContextItem(BaseModel):
    """One retrievable piece of context with provenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    ref_id: str
    text: str
    timestamp: AwareDatetime | None = None
    validated: bool = False
    evidence_refs: tuple[str, ...] = ()
    suspicious: bool = False
    score: float = 0.0


class ContextProfile(BaseModel):
    """What an agent needs. Selects retrieval categories; never grants authorization."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    agent_id: str
    version: str
    redis: tuple[str, ...]
    postgres: tuple[str, ...]
    include_runbooks: bool = False
    max_context_tokens: int = Field(gt=200)
    must_keep_kinds: tuple[str, ...] = ()
    restrictions: tuple[str, ...] = ()


class AgentContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    incident_id: str
    agent_id: str
    current_task: str
    incident_metadata: dict[str, Any]
    service_metadata: dict[str, Any] = Field(default_factory=dict)
    relevant_evidence: list[dict[str, Any]] = Field(default_factory=list)
    historical_context: list[dict[str, Any]] = Field(default_factory=list)
    runbook_context: list[dict[str, Any]] = Field(default_factory=list)
    previous_summary: str | None = None
    restrictions: list[str] = Field(default_factory=list)
    unavailable_sources: list[str] = Field(default_factory=list)
    truncated: bool = False
    estimated_tokens: int = 0
    context_version: str = "1.0"
    profile_version: str = ""

