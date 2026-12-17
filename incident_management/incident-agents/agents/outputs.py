"""Structured outputs the LLM must produce. Application code turns them into trusted records."""

from pydantic import BaseModel, ConfigDict, Field

from contracts.actions import ParamValue
from contracts.findings import FindingCategory
from contracts.ids import Identifier
from contracts.rca import RejectedHypothesis


class _Output(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class FindingDraft(_Output):
    category: FindingCategory
    observation: str = Field(min_length=1, max_length=2000)
    evidence_refs: list[Identifier] = Field(min_length=1, max_length=20)
    confidence: float = Field(ge=0.0, le=1.0)
    contradicts: list[Identifier] = Field(default_factory=list, max_length=20)


class InvestigationOutput(_Output):
    findings: list[FindingDraft] = Field(max_length=10)
    summary: str = Field(max_length=1000)


class PlannedTask(_Output):
    agent_id: str = Field(max_length=64)
    question: str = Field(min_length=1, max_length=300)


class MasterPlanDraft(_Output):
    tasks: list[PlannedTask] = Field(min_length=1, max_length=6)
    rationale: str = Field(default="", max_length=500)


class RcaDraft(_Output):
    root_cause: str = Field(min_length=1, max_length=2000)
    supporting_finding_ids: list[Identifier] = Field(min_length=1, max_length=50)
    supporting_evidence: list[Identifier] = Field(min_length=1, max_length=50)
    rejected_hypotheses: list[RejectedHypothesis] = Field(default_factory=list, max_length=10)
    acknowledged_contradictions: list[Identifier] = Field(default_factory=list, max_length=20)
    confidence: float = Field(ge=0.0, le=1.0)
    summary: str = Field(default="", max_length=1000)


class RemedyDraft(_Output):
    action_type: str = Field(min_length=1, max_length=64)
    target: Identifier
    parameters: dict[str, ParamValue] = Field(default_factory=dict, max_length=10)
    rollback_plan: str = Field(min_length=1, max_length=1000)
    rationale: str = Field(default="", max_length=1000)
    evidence_refs: list[Identifier] = Field(min_length=1, max_length=20)
