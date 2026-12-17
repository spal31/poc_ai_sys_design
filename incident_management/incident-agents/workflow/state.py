"""Concise graph state: ids, statuses and small dicts. Raw telemetry never enters a checkpoint."""

import operator
from typing import Annotated, Any, Final, TypedDict


class IncidentStatus:
    """Lifecycle names as plain strings so checkpoints hold only JSON-safe primitives."""

    RECEIVED: Final = "RECEIVED"
    VALIDATED: Final = "VALIDATED"
    INVESTIGATION_PLANNED: Final = "INVESTIGATION_PLANNED"
    INVESTIGATING: Final = "INVESTIGATING"
    EVIDENCE_READY: Final = "EVIDENCE_READY"
    RCA_PENDING: Final = "RCA_PENDING"
    RCA_VALIDATED: Final = "RCA_VALIDATED"
    REMEDY_PLANNED: Final = "REMEDY_PLANNED"
    SANDBOX_VALIDATED: Final = "SANDBOX_VALIDATED"
    AWAITING_APPROVAL: Final = "AWAITING_APPROVAL"
    REMEDIATION_EXECUTED: Final = "REMEDIATION_EXECUTED"
    VERIFYING: Final = "VERIFYING"
    RECOVERED: Final = "RECOVERED"
    RECOVERY_FAILED: Final = "RECOVERY_FAILED"
    ESCALATED: Final = "ESCALATED"


class IncidentWorkflowState(TypedDict, total=False):
    incident_payload: dict[str, Any]
    incident_id: str
    environment: str
    trace_id: str
    incident_status: str
    investigation_plan: dict[str, Any]
    plan_source: str
    task_results: Annotated[list[dict[str, Any]], operator.add]
    investigation_round: int
    route: str
    rca_attempts: int
    rca_status: str
    rca_report_id: str
    rca_issues: list[str]
    remedy_attempts: int
    remedy_status: str
    remedy_reasons: list[str]
    remediation: dict[str, Any]
    plan_hash: str
    requires_approval: bool
    approval_status: str
    approval_expires_at: str
    halted: bool
    """Set when a node hit a store outage: every router then escalates."""
    approval_id: str
    execution_status: str
    verification_status: str
    errors: Annotated[list[dict[str, Any]], operator.add]
