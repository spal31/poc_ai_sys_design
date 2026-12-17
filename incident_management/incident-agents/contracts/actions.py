"""Remediation proposal, approval and execution contracts."""

import hashlib
import json
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from contracts.ids import Identifier

ParamValue = str | int | float | bool


class ActionType(StrEnum):
    READ_POD_STATUS = "read_pod_status"
    GENERATE_PLAN = "generate_plan"
    RESTART_POD = "restart_pod"
    SCALE_REPLICAS = "scale_replicas"
    UPDATE_CONFIG = "update_config"
    DELETE_RESOURCE = "delete_resource"


class RemediationProposal(BaseModel):
    """What the Remedy Agent proposes. Never executable on its own."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = 1

    remediation_id: Identifier
    incident_id: Identifier
    action_type: str = Field(min_length=1, max_length=64)
    target: Identifier
    parameters: dict[str, ParamValue] = Field(default_factory=dict, max_length=10)
    environment: Identifier
    rollback_plan: str = Field(min_length=1, max_length=1000)
    rationale: str = Field(default="", max_length=1000)
    evidence_refs: list[Identifier] = Field(min_length=1, max_length=20)


def compute_plan_hash(proposal: RemediationProposal) -> str:
    """Hash of what is approved and executed, including the rollback plan the approver saw.

    Rationale and evidence refs are excluded: they explain the plan but are not executed."""
    canonical = json.dumps(
        {
            "incident_id": proposal.incident_id,
            "remediation_id": proposal.remediation_id,
            "action_type": proposal.action_type,
            "target": proposal.target,
            "parameters": proposal.parameters,
            "environment": proposal.environment,
            "rollback_plan": proposal.rollback_plan,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ApprovalRecord(BaseModel):
    """Approval bound to one exact action. Issued by the approval service, never by an LLM."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = 1

    approval_id: Identifier
    incident_id: Identifier
    remediation_id: Identifier
    action_type: str
    target: Identifier
    parameters: dict[str, ParamValue]
    environment: Identifier
    plan_hash: str
    approved_by: str = Field(min_length=1, max_length=128)
    expires_at: AwareDatetime


class SimulationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    remediation_id: Identifier
    plan_hash: str
    passed: bool
    checks: dict[str, bool]
    detail: str = Field(max_length=500)


class ExecutionResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    remediation_id: Identifier
    plan_hash: str
    applied: bool
    replayed: bool = False
    detail: str = Field(max_length=500)
