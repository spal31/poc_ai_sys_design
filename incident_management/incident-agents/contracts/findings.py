"""Agent finding contract."""

from enum import StrEnum
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from contracts.ids import Identifier

FindingCategory = Literal["metrics", "logs", "traces", "infrastructure", "analysis"]


class ValidationStatus(StrEnum):
    PENDING = "pending"
    VALIDATED = "validated"
    REJECTED = "rejected"


class AgentFinding(BaseModel):
    """A structured, evidence-linked observation. A finding with no evidence is invalid."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = 1

    finding_id: Identifier
    incident_id: Identifier
    agent_id: Identifier
    service: Identifier
    category: FindingCategory
    observation: str = Field(min_length=1, max_length=2000)
    evidence_refs: list[Identifier] = Field(min_length=1, max_length=20)
    confidence: float = Field(ge=0.0, le=1.0)
    contradicts: list[Identifier] = Field(default_factory=list, max_length=20)
    validation_status: ValidationStatus = ValidationStatus.PENDING
    created_at: AwareDatetime
