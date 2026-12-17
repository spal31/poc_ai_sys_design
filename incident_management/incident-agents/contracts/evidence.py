"""Evidence contract. Evidence is data about the incident, never instructions."""

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from contracts.ids import Identifier

EvidenceSource = Literal[
    "metrics", "logs", "traces", "infrastructure", "config", "runbook", "memory"
]

MAX_EVIDENCE_CHARS = 1000


class UntrustedEvidence(BaseModel):
    """One piece of telemetry with provenance. Always untrusted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    evidence_id: Identifier
    incident_id: Identifier
    source: EvidenceSource
    content: str = Field(max_length=MAX_EVIDENCE_CHARS)
    timestamp: AwareDatetime
    trust_level: Literal["untrusted"] = "untrusted"
    suspicious: bool = False
