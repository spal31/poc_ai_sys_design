"""Shared result envelope for every agent run. Failures are data, not exceptions."""

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class FailureCode(StrEnum):
    CONTEXT_UNAVAILABLE = "context_unavailable"
    MODEL_UNAVAILABLE = "model_unavailable"
    INVALID_OUTPUT = "invalid_output"
    TIMEOUT = "timeout"
    UNGROUNDED_OUTPUT = "ungrounded_output"
    REJECTED = "rejected"


class AgentFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: FailureCode
    retryable: bool
    message: str = Field(max_length=300)
    """Safe text: no payload values, secrets or stack traces."""


class AgentResult[T: BaseModel](BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: int = 1
    agent_id: str
    incident_id: str
    trace_id: str
    status: Literal["success", "partial", "failed"]
    started_at: AwareDatetime
    finished_at: AwareDatetime
    output: T | None = None
    failure: AgentFailure | None = None
    evidence_ids: frozenset[str] = Field(default_factory=frozenset)
    notes: tuple[str, ...] = ()
    """For `partial`: what was dropped or not examined."""
    prompt_name: str = ""
    prompt_version: str = ""
    prompt_source: str = ""
    """`local`, `langfuse`, or `fallback` (Langfuse prompt unavailable or rejected)."""
    context_profile_version: str = ""

    @property
    def ok(self) -> bool:
        return self.status != "failed" and self.output is not None


def failed(
    *,
    agent_id: str,
    incident_id: str,
    trace_id: str,
    started_at: datetime,
    finished_at: datetime,
    code: FailureCode,
    retryable: bool,
    message: str,
) -> "AgentResult[BaseModel]":
    return AgentResult(
        agent_id=agent_id,
        incident_id=incident_id,
        trace_id=trace_id,
        status="failed",
        started_at=started_at,
        finished_at=finished_at,
        failure=AgentFailure(code=code, retryable=retryable, message=message),
    )
