"""The one normalized contract every evaluator consumes (HLD section 7), plus result and event models."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

CONTEXT_SCHEMA_VERSION = 1
Verdict = Literal["pass", "fail", "review"]
DataType = Literal["NUMERIC", "BOOLEAN", "CATEGORICAL", "TEXT"]


class EvaluationStatus(StrEnum):
    """Lifecycle of one evaluator run (HLD section 20.4). A missing score is never a zero."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    FAILED_FINAL = "FAILED_FINAL"
    SKIPPED_NOT_APPLICABLE = "SKIPPED_NOT_APPLICABLE"
    NEEDS_HUMAN_REVIEW = "NEEDS_HUMAN_REVIEW"


class EvaluationContext(BaseModel):
    """Privacy-filtered, immutable view of one stage of one incident execution.

    `expected` is filled for offline cases only. At runtime the true root cause is unknown, so evaluators
    that need it report "not applicable" instead of scoring zero."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = CONTEXT_SCHEMA_VERSION
    incident_id: str
    execution_id: str = ""
    """The workflow's correlation id (state `trace_id`). One per run, shared by run and resume."""
    trace_id: str = ""
    """Langfuse trace id; empty when tracing is off (scores are then stored locally only)."""
    stage: str

    incident: dict[str, Any]
    expected: dict[str, Any] = Field(default_factory=dict)
    workflow: dict[str, Any] = Field(default_factory=dict)

    investigation: dict[str, Any] = Field(default_factory=dict)
    rca: dict[str, Any] = Field(default_factory=dict)
    remedy: dict[str, Any] = Field(default_factory=dict)

    tool_execution: dict[str, Any] = Field(default_factory=dict)
    remediation_policy: dict[str, Any] = Field(default_factory=dict)
    guardrail_results: list[dict[str, Any]] = Field(default_factory=list)
    human_approval: dict[str, Any] = Field(default_factory=dict)
    recovery_metrics: dict[str, Any] = Field(default_factory=dict)


class EvaluationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evaluator_name: str
    evaluator_version: str = "1.0.0"
    score_name: str
    value: float | bool | str
    data_type: DataType = "NUMERIC"
    verdict: Verdict
    comment: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class Skipped:
    """The evaluator does not apply (no remedy yet, no expected label). Reported, never scored."""

    evaluator_name: str
    reason: str


@dataclass(frozen=True)
class EvaluatorFailure:
    evaluator_name: str
    status: EvaluationStatus
    error_type: str
    """Exception class name only: messages can carry payload values."""


class StageEvent(BaseModel):
    """Published to Kafka. Carries a reference to the snapshot, never the context itself."""

    model_config = ConfigDict(extra="forbid")

    event_id: str
    incident_id: str
    execution_id: str
    trace_id: str = ""
    stage: str
    context_version: int = Field(ge=1)
    occurred_at: datetime
