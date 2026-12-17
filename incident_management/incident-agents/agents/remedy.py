"""Remedy Agent: proposes a simulator-only remediation; policy and sandbox validate it.

This module never applies anything. Application is the executor's job (`executor/`).
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from agents import prompts
from agents.outputs import RemedyDraft
from agents.runner import AgentRunner, AgentSpec, trusted_context
from bootstrap import Platform
from contracts import agents
from contracts.actions import RemediationProposal, SimulationResult
from contracts.findings import ValidationStatus
from pydantic import ValidationError

SPEC = AgentSpec(agents.REMEDY, prompts.REMEDY, ("memory", "remediation"))


@dataclass(frozen=True)
class RemedyOutcome:
    status: Literal["ready", "rejected", "sandbox_failed", "failed"]
    proposal: RemediationProposal | None = None
    simulation: SimulationResult | None = None
    requires_approval: bool = True
    reasons: tuple[str, ...] = ()


class RemedyAgent:
    def __init__(
        self, platform: Platform, runner: AgentRunner, clock: Callable[[], datetime]
    ) -> None:
        self._platform = platform
        self._runner = runner
        self._clock = clock

    async def propose(
        self, incident_id: str, *, attempt: int, trace_id: str, feedback: str = ""
    ) -> RemedyOutcome:
        rca = await self._platform.active.get_rca(incident_id)
        if rca is None or rca.validation_status is not ValidationStatus.VALIDATED:
            return RemedyOutcome("rejected", reasons=("rca_not_validated",))
        metadata = await self._platform.active.get_metadata(incident_id)
        if metadata is None:
            return RemedyOutcome("failed", reasons=("context_unavailable",))

        result = await self._runner.run(
            SPEC,
            incident_id=incident_id,
            task="Create a simulator-only remediation plan",
            output_model=RemedyDraft,
            extra_instructions=feedback,
            trace_id=trace_id,
        )
        if not result.ok or not isinstance(result.output, RemedyDraft):
            code = result.failure.code.value if result.failure else "invalid_output"
            return RemedyOutcome("failed", reasons=(code,))
        draft = result.output

        allowed_refs = set(result.evidence_ids) | set(rca.supporting_evidence)
        if not set(draft.evidence_refs) <= allowed_refs:
            return RemedyOutcome("rejected", reasons=("ungrounded_evidence",))
        try:
            proposal = RemediationProposal(
                remediation_id=f"REM-{incident_id}-{attempt}",
                incident_id=incident_id,
                action_type=draft.action_type,
                target=draft.target,
                parameters=draft.parameters,
                environment=metadata.environment,  # never taken from the model
                rollback_plan=draft.rollback_plan,
                rationale=draft.rationale,
                evidence_refs=draft.evidence_refs,
            )
        except ValidationError:
            return RemedyOutcome("rejected", reasons=("invalid_proposal",))

        decision = self._platform.action_policy.evaluate(proposal)
        if not decision.allowed:
            return RemedyOutcome("rejected", proposal, reasons=(decision.reason_code,))

        # Dry-run through the gateway so the call is authorised, validated and audited.
        context = trusted_context(agents.REMEDY, incident_id, metadata.environment, trace_id)
        try:
            tool_result = await self._platform.gateway.execute(
                "simulate_remediation", proposal.model_dump(mode="json"), context
            )
        finally:
            self._platform.gateway.release(context.execution_id)
        if tool_result.status != "ok" or tool_result.data is None:
            return RemedyOutcome(
                "rejected", proposal, reasons=(tool_result.error_code or "simulation_error",)
            )
        simulation = SimulationResult.model_validate(tool_result.data["result"])
        requires_approval = bool(tool_result.data.get("requires_approval", True))
        if not simulation.passed:
            failing = tuple(f"check_failed:{k}" for k, ok in simulation.checks.items() if not ok)
            return RemedyOutcome("sandbox_failed", proposal, simulation, requires_approval, failing)
        return RemedyOutcome("ready", proposal, simulation, requires_approval)
