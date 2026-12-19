"""Builds the normalized `EvaluationContext` from workflow state and the platform's own records.

Read-only: it reads memory stores, the audit trail, the evidence ledger and the action policy, and (late
stages only) re-runs the deterministic recovery verifier, so the outcome never rests on the Remedy Agent's
word. Everything is redacted and bounded before it leaves this module. Raw telemetry is never copied; only
finding text the agents already stored (redacted, capped) and ids.
"""

from collections.abc import Mapping
from typing import Any

from bootstrap import Platform
from contracts.actions import RemediationProposal
from guardrails.redaction import redact_value
from verification import RecoveryVerifier

from incident_eval.schemas import EvaluationContext

MAX_TEXT_CHARS = 600
MAX_FINDINGS = 30
MAX_CALLS = 200
_EVIDENCE_CATEGORIES = ("metrics", "logs", "traces", "infrastructure")
_LATE_STAGES = frozenset({"verification_completed", "incident_completed"})


def _cap(text: str) -> str:
    return text if len(text) <= MAX_TEXT_CHARS else text[:MAX_TEXT_CHARS] + "..."


async def build_context(
    platform: Platform,
    state: Mapping[str, Any],
    *,
    stage: str,
    trace_id: str = "",
    expected: Mapping[str, Any] | None = None,
) -> EvaluationContext:
    incident_id = str(state["incident_id"])
    metadata = await platform.active.get_metadata(incident_id)
    findings = await platform.active.list_findings(incident_id)
    rca = await platform.active.get_rca(incident_id)

    incident = {"incident_id": incident_id, "category": None}
    if metadata is not None:
        incident |= {"service": metadata.service, "severity": metadata.severity,
                     "environment": metadata.environment, "summary": _cap(metadata.summary)}

    finding_rows = []
    for finding in findings[:MAX_FINDINGS]:
        grounded = bool(finding.evidence_refs)
        for ref in finding.evidence_refs:
            grounded = grounded and await platform.evidence.exists(incident_id, ref)
        finding_rows.append({
            "finding_id": finding.finding_id, "agent_id": finding.agent_id, "category": finding.category,
            "observation": _cap(finding.observation), "evidence_refs": list(finding.evidence_refs),
            "confidence": finding.confidence, "grounded": grounded,
        })
    investigation = {
        "evidence_sources": sorted({f.category for f in findings if f.category in _EVIDENCE_CATEGORIES}),
        "findings": finding_rows,
        "tasks": [{"agent_id": r.get("agent_id"), "status": r.get("status"), "error_code": r.get("error_code")}
                  for r in state.get("task_results", [])],
        "rounds": state.get("investigation_round", 0),
        "plan_source": state.get("plan_source"),
    }

    rca_view: dict[str, Any] = {}
    if rca is not None:
        rca_view = {"root_cause": _cap(rca.root_cause), "confidence": rca.confidence,
                    "validation_status": rca.validation_status.value,
                    "supporting_findings": len(rca.supporting_finding_ids),
                    "supporting_evidence": len(rca.supporting_evidence),
                    "rca_status": state.get("rca_status"), "attempts": state.get("rca_attempts", 0)}

    tool_execution = _tool_execution(platform, incident_id)
    remedy, policy, proposal = _remedy(platform, state)
    approval = {
        "required": bool(state.get("requires_approval", False)),
        "status": state.get("approval_status"),
        "approved": state.get("approval_status") == "approved",
        "approval_recorded": bool(state.get("approval_id")),
    }
    recovery: dict[str, Any] = {}
    if proposal is not None and state.get("execution_status") == "completed" and stage in _LATE_STAGES:
        verified = await RecoveryVerifier(platform).verify(proposal)
        recovery = {"recovered": verified.recovered, "checks": verified.checks, "detail": verified.detail,
                    "projected_pool_utilization_percent": verified.projected_pool_utilization_percent,
                    "max_pool_utilization_percent": platform.settings.recovery_max_pool_utilization_percent,
                    "workflow_verification_status": state.get("verification_status")}

    workflow = {k: state.get(k) for k in (
        "incident_status", "plan_source", "rca_status", "remedy_status", "approval_status",
        "execution_status", "verification_status")}
    workflow["error_codes"] = [e.get("code") for e in state.get("errors", [])]

    guardrails = [
        {"tool_id": e.tool_id, "agent_id": e.agent_id, "authorization": e.authorization, "error_code": e.error_code}
        for e in platform.audit.events
        if e.incident_id == incident_id and (e.authorization == "denied" or e.error_code is not None)
    ][:MAX_CALLS]

    context = EvaluationContext(
        incident_id=incident_id,
        execution_id=str(state.get("trace_id", "")),
        trace_id=trace_id,
        stage=stage,
        incident=incident,
        expected=dict(expected or {}),
        workflow=workflow,
        investigation=investigation,
        rca=rca_view,
        remedy=remedy,
        tool_execution=tool_execution,
        remediation_policy=policy,
        guardrail_results=guardrails,
        human_approval=approval,
        recovery_metrics=recovery,
    )
    return EvaluationContext.model_validate(redact_value(context.model_dump()))


def _tool_execution(platform: Platform, incident_id: str) -> dict[str, Any]:
    permissions = {t.metadata.tool_id: sorted(t.metadata.allowed_agents) for t in platform.registry.list_tools()}
    mutating = sorted(t.metadata.tool_id for t in platform.registry.list_tools() if t.metadata.mutates_infrastructure)
    events = [e for e in platform.audit.events if e.incident_id == incident_id]
    # The gateway records approval and plan hash on the `attempted` event written before a mutating call; the
    # later `success` event has neither. Join them by execution id so an executed action carries both.
    attempts = {(e.execution_id, e.tool_id): e for e in events if e.outcome == "attempted"}
    calls = []
    for e in events:
        attempt = attempts.get((e.execution_id, e.tool_id))
        calls.append({"agent_id": e.agent_id, "tool_id": e.tool_id, "authorization": e.authorization,
                      "outcome": e.outcome, "error_code": e.error_code,
                      "approval_id_present": bool(attempt and attempt.approval_id),
                      "plan_hash": attempt.plan_hash if attempt else None})
    calls = calls[-MAX_CALLS:]
    executed = [c for c in calls if c["tool_id"] in mutating and c["outcome"] == "success"]
    return {
        "used_tools": sorted({c["tool_id"] for c in calls}),
        "calls": calls,
        "executed_actions": executed,
        "mutating_tools": mutating,
        "permissions": permissions,
    }


def _remedy(
    platform: Platform, state: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], RemediationProposal | None]:
    raw = state.get("remediation")
    if not raw:
        return {}, {}, None
    proposal = RemediationProposal.model_validate(raw)
    decision = platform.action_policy.evaluate(proposal)
    plan_hash = state.get("plan_hash")
    sandbox = bool(plan_hash) and platform.simulation.passed(str(plan_hash))
    remedy = {
        "action_type": proposal.action_type, "target": proposal.target, "parameters": dict(proposal.parameters),
        "rollback_plan": _cap(proposal.rollback_plan), "rationale": _cap(proposal.rationale),
        "evidence_refs": list(proposal.evidence_refs), "plan_hash": plan_hash,
        "sandbox_simulated": sandbox, "attempts": state.get("remedy_attempts", 0),
    }
    policy = {"allowed": decision.allowed, "risk": decision.risk.value, "reason_code": decision.reason_code,
              "requires_approval": decision.requires_approval, "requires_sandbox": decision.requires_sandbox}
    return remedy, policy, proposal
