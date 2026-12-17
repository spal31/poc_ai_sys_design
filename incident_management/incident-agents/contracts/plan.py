"""Investigation plan contracts (Master Orchestration Agent)."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from contracts.ids import Identifier

InvestigatorId = Literal["metrics_investigator", "logs_investigator", "infrastructure_analyst"]
CATEGORY_BY_AGENT: dict[str, str] = {
    "metrics_investigator": "metrics",
    "logs_investigator": "logs",
    "infrastructure_analyst": "infrastructure",
}
REQUIRED_AGENTS: frozenset[str] = frozenset({"metrics_investigator", "logs_investigator"})


class InvestigationTask(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: Identifier
    agent_id: InvestigatorId
    question: str = Field(min_length=1, max_length=300)
    required_output: Literal["finding"] = "finding"
    depends_on: list[Identifier] = Field(default_factory=list, max_length=5)
    timeout_seconds: int = Field(default=120, ge=1, le=600)


class InvestigationPlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = 1
    incident_id: Identifier
    plan_id: Identifier
    tasks: list[InvestigationTask] = Field(min_length=1, max_length=6)
    execution_mode: Literal["parallel", "sequential"] = "parallel"


class AgentTaskResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: Identifier
    agent_id: str
    status: Literal["completed", "failed", "timed_out"]
    finding_ids: list[Identifier] = Field(default_factory=list)
    error_code: str | None = None
