"""Execution-time gate for side-effecting tools: policy, sandbox and exact approval."""

from collections.abc import Callable
from datetime import datetime

from pydantic import BaseModel, ValidationError

from contracts.actions import RemediationProposal, compute_plan_hash
from guardrails.action_policy import NON_EXECUTABLE_ACTIONS, ActionPolicyEngine
from guardrails.approval import ApprovalStore, verify_approval
from guardrails.errors import ActionRejected
from tool_platform.gateway.execution_context import ToolExecutionContext


class ActionGate:
    def __init__(
        self,
        policy: ActionPolicyEngine,
        approvals: ApprovalStore,
        *,
        simulation_passed: Callable[[str], bool],
        clock: Callable[[], datetime],
    ) -> None:
        self._policy = policy
        self._approvals = approvals
        self._simulation_passed = simulation_passed
        self._clock = clock

    def check(self, args: BaseModel, context: ToolExecutionContext) -> None:
        try:
            proposal = RemediationProposal.model_validate(args.model_dump())
        except ValidationError as err:
            raise ActionRejected("invalid_proposal", "Not a valid remediation plan.") from err
        if proposal.action_type in NON_EXECUTABLE_ACTIONS:
            raise ActionRejected("not_executable", "This action type cannot be executed.")
        decision = self._policy.evaluate(proposal)
        if not decision.allowed:
            raise ActionRejected(decision.reason_code, "Action is not allowed by policy.")
        if proposal.incident_id != context.incident_id:
            raise ActionRejected("approval_mismatch", "Action is outside the incident scope.")
        if decision.requires_sandbox and not self._simulation_passed(compute_plan_hash(proposal)):
            raise ActionRejected("sandbox_required", "Action has not passed sandbox simulation.")
        # Anything reaching the executor is verified, whatever the policy's approval flag says:
        # a non-null approval_id alone is never accepted.
        record = None if context.approval_id is None else self._approvals.get(context.approval_id)
        verify_approval(record, proposal, now=self._clock())
        self._approvals.consume(record.approval_id)  # single use: a replay needs a new approval
