"""Models stored in active and durable memory."""

from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from contracts.findings import AgentFinding
from contracts.ids import Identifier
from contracts.incident import IncidentStatus
from contracts.rca import RcaReport


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class VersionedText(_Frozen):
    text: str = Field(max_length=4000)
    version: int = Field(ge=1)


class IncidentEvent(_Frozen):
    sequence: int
    event_type: str
    data: dict[str, Any]
    at: AwareDatetime


class RunbookRecord(_Frozen):
    runbook_id: Identifier
    title: str = Field(max_length=200)
    services: tuple[str, ...]
    body: str = Field(max_length=6000)


class IncidentRecord(_Frozen):
    incident_id: Identifier
    service: Identifier
    severity: str
    environment: Identifier
    started_at: AwareDatetime
    resolved_at: AwareDatetime | None
    status: IncidentStatus
    summary: str = Field(max_length=2000)


class KnowledgeRecord(_Frozen):
    """Searchable durable knowledge. The embedding column is added by the pgvector store."""

    knowledge_id: Identifier
    incident_id: Identifier
    service: Identifier
    category: str
    summary: str = Field(max_length=2000)
    validated: bool
    created_at: AwareDatetime


class RemediationRecord(_Frozen):
    remediation_id: Identifier
    incident_id: Identifier
    service: Identifier
    action_type: str
    parameters: dict[str, str | int | float | bool]
    risk_level: str
    approval_status: Literal["not_required", "approved", "rejected"]
    execution_status: Literal["not_executed", "executed", "failed"]
    outcome: Literal["success", "failed", "unknown"]
    rollback_details: str = Field(max_length=1000)
    created_at: AwareDatetime


class ConsolidationBundle(_Frozen):
    """Everything persisted for one resolved incident, written in one transaction."""

    incident: IncidentRecord
    findings: tuple[AgentFinding, ...]
    rca: RcaReport
    remediation: RemediationRecord | None
    knowledge: tuple[KnowledgeRecord, ...]
