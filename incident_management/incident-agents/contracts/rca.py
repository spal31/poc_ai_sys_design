"""RCA report contract."""

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from contracts.findings import ValidationStatus
from contracts.ids import Identifier


class RejectedHypothesis(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    hypothesis: str = Field(min_length=1, max_length=500)
    reason: str = Field(min_length=1, max_length=500)
    evidence_refs: list[Identifier] = Field(default_factory=list, max_length=20)


class RcaReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = 1

    rca_id: Identifier
    incident_id: Identifier
    service: Identifier
    root_cause: str = Field(min_length=1, max_length=2000)
    supporting_finding_ids: list[Identifier] = Field(min_length=1, max_length=50)
    supporting_evidence: list[Identifier] = Field(min_length=1, max_length=50)
    rejected_hypotheses: list[RejectedHypothesis] = Field(default_factory=list)
    acknowledged_contradictions: list[Identifier] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    validation_status: ValidationStatus = ValidationStatus.PENDING
    reviewed_by: str | None = None
    created_at: AwareDatetime
