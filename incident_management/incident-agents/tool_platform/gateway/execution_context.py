"""Trusted execution context created by the application, never by the LLM."""

from pydantic import BaseModel, ConfigDict


class ToolExecutionContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    agent_id: str
    incident_id: str
    environment: str
    execution_id: str
    correlation_id: str
    user_identity: str | None = None
    approval_id: str | None = None
