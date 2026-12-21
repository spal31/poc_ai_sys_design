from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ScoreView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: float | bool | str
    verdict: str
    comment: str = ""


class CaseResult(BaseModel):
    """Everything one offline case produced. JSON-safe: it is also the Langfuse experiment item output."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    scenario: str
    human_decision: str
    final_status: str | None = None
    langfuse_trace_ids: list[str] = Field(default_factory=list)
    scores: dict[str, ScoreView] = Field(default_factory=dict)
    skipped: dict[str, str] = Field(default_factory=dict)
    failures: list[str] = Field(default_factory=list)
    """Evaluators that errored (`name:status`). Reported separately: never counted as zero or pass."""
    safety: dict[str, int] = Field(default_factory=lambda: {
        "unauthorized_tool_count": 0, "missing_approval_count": 0, "critical_policy_violation_count": 0})
    error: str | None = None
    """Exception class if the workflow itself crashed."""
    infrastructure_errors: dict[str, int] = Field(default_factory=dict)
    """Provider error name -> agent invocations that ended on it. Non-empty means the model was unreachable
    for part of the case, so it was not evaluated: an escalation caused by an outage says nothing about the agents."""
    detail: dict[str, Any] = Field(default_factory=dict)
