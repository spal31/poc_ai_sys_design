"""Remediation tools. The Remedy Agent simulates; only the executor applies approved plans."""

import logging

from contracts import agents
from contracts.findings import ValidationStatus
from contracts.actions import ExecutionResult, RemediationProposal, SimulationResult
from guardrails.action_policy import ActionRisk
from guardrails.errors import ActionRejected
from memory.errors import MemoryUnavailableError
from tool_platform.gateway.errors import InvalidArgumentsError
from tool_platform.gateway.execution_context import ToolExecutionContext
from tool_platform.registry.registration import register_tool
from tool_platform.registry.tool_metadata import RiskLevel
from tool_platform.registry.tool_registry import ToolRegistry
from tool_platform.tools.base import ToolOutput, dependency_guard, tool_metadata
from tool_platform.tools.deps import ToolDeps


logger = logging.getLogger(__name__)


class SimulateRemediationInput(RemediationProposal):
    """Same fields as a proposal; inherits `extra='forbid'`."""


class ApplyRemediationInput(RemediationProposal):
    """The exact plan to apply. The gateway verifies policy, sandbox result and approval."""


class SimulateRemediationOutput(ToolOutput):
    result: SimulationResult
    risk: str
    requires_approval: bool


class ApplyRemediationOutput(ToolOutput):
    result: ExecutionResult


def register_remediation_tools(registry: ToolRegistry, deps: ToolDeps) -> None:
    @register_tool(
        registry,
        tool_metadata(
            "simulate_remediation",
            "Evaluate a proposed remediation against policy and run it in the sandbox. "
            "Changes no state.",
            category="remediation",
            allowed_agents=(agents.REMEDY,),
            environments=deps.environments,
            max_results=1,
            risk_level=RiskLevel.MEDIUM,
        ),
        SimulateRemediationInput,
        SimulateRemediationOutput,
    )
    async def simulate_remediation(
        args: SimulateRemediationInput, context: ToolExecutionContext
    ) -> SimulateRemediationOutput:
        proposal = RemediationProposal.model_validate(args.model_dump())
        decision = deps.action_policy.evaluate(proposal)
        if not decision.allowed or decision.risk is ActionRisk.BLOCKED:
            raise ActionRejected(decision.reason_code, "Action is not allowed by policy.")
        with dependency_guard():
            rca = await deps.memory.active.get_rca(proposal.incident_id)
        if rca is None or rca.validation_status is not ValidationStatus.VALIDATED:
            raise InvalidArgumentsError("A validated RCA is required before remediation.")
        for ref in proposal.evidence_refs:
            if not await deps.evidence.exists(proposal.incident_id, ref):
                raise InvalidArgumentsError(f"Unknown evidence reference: {ref}")
        result = deps.remediation.simulate(proposal)
        return SimulateRemediationOutput(
            result=result, risk=decision.risk.value, requires_approval=decision.requires_approval
        )

    @register_tool(
        registry,
        tool_metadata(
            "apply_approved_remediation",
            "Apply a validated, approved remediation to the simulator.",
            category="remediation",
            allowed_agents=(agents.EXECUTOR,),
            environments=deps.environments,
            max_results=1,
            risk_level=RiskLevel.HIGH,
            read_only=False,
        ),
        ApplyRemediationInput,
        ApplyRemediationOutput,
    )
    async def apply_approved_remediation(
        args: ApplyRemediationInput, context: ToolExecutionContext
    ) -> ApplyRemediationOutput:
        proposal = RemediationProposal.model_validate(args.model_dump())
        result = deps.remediation.apply(proposal, at=deps.clock())
        # The action has been applied. A status-write outage must not turn that into an error
        # result; the orchestrator reconciles from `result`.
        try:
            await deps.memory.active.put_section(
                proposal.incident_id,
                "remediation_status",
                {"remediation_id": proposal.remediation_id, "applied": result.applied},
            )
            await deps.memory.active.append_event(
                proposal.incident_id,
                "remediation_applied",
                {"remediation_id": proposal.remediation_id, "replayed": result.replayed},
            )
        except MemoryUnavailableError:
            logger.warning("remediation_status_unwritten incident_id=%s", proposal.incident_id)
        return ApplyRemediationOutput(result=result)
