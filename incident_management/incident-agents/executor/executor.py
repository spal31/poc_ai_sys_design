"""Separate executor. It is not an LLM agent and is never handed to one.

It still goes through the Tool Gateway, whose `ActionGate` re-checks the action policy,
the sandbox result for this exact plan hash and a verified single-use approval.
"""

import uuid
from dataclasses import dataclass

from pydantic import ValidationError

from bootstrap import Platform
from contracts import agents
from contracts.actions import ExecutionResult, RemediationProposal, compute_plan_hash
from tool_platform import ToolExecutionContext


@dataclass(frozen=True)
class ExecutionOutcome:
    status: str
    """`completed` or `rejected`."""
    plan_hash: str
    result: ExecutionResult | None = None
    error_code: str | None = None
    idempotency_key: str = ""


class RemediationExecutor:
    def __init__(self, platform: Platform) -> None:
        self._gateway = platform.gateway

    async def execute(
        self,
        proposal: RemediationProposal,
        *,
        approval_id: str | None,
        environment: str,
        correlation_id: str,
    ) -> ExecutionOutcome:
        plan_hash = compute_plan_hash(proposal)
        context = ToolExecutionContext(
            agent_id=agents.EXECUTOR,
            incident_id=proposal.incident_id,
            environment=environment,
            execution_id=f"{agents.EXECUTOR}-{uuid.uuid4().hex[:12]}",
            correlation_id=correlation_id,
            approval_id=approval_id,
        )
        try:
            result = await self._gateway.execute(
                "apply_approved_remediation", proposal.model_dump(mode="json"), context
            )
        finally:
            self._gateway.release(context.execution_id)
        if result.status != "ok" or result.data is None:
            return ExecutionOutcome("rejected", plan_hash, error_code=result.error_code)
        try:
            executed = ExecutionResult.model_validate(result.data["result"])
        except (ValidationError, KeyError):
            return ExecutionOutcome("rejected", plan_hash, error_code="malformed_execution_result")
        return ExecutionOutcome(
            "completed",
            plan_hash,
            executed,
            idempotency_key=plan_hash,  # the adapter is idempotent per plan hash
        )
