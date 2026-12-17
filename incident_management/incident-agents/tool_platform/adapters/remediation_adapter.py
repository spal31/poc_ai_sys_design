"""Simulated remediation sandbox and executor."""

from datetime import datetime

from contracts.actions import (
    ActionType,
    ExecutionResult,
    RemediationProposal,
    SimulationResult,
    compute_plan_hash,
)


class SimulationLedger:
    def __init__(self) -> None:
        self._passed: set[str] = set()

    def record(self, result: SimulationResult) -> None:
        if result.passed:
            self._passed.add(result.plan_hash)

    def passed(self, plan_hash: str) -> bool:
        return plan_hash in self._passed


class RemediationAdapter:
    """Applies actions to an in-process copy of simulator state. Idempotent per plan hash."""

    def __init__(self, ledger: SimulationLedger, initial_state: dict[str, dict[str, int]]) -> None:
        self._ledger = ledger
        self._state = {target: dict(values) for target, values in initial_state.items()}
        self._applied: dict[str, ExecutionResult] = {}

    def simulate(self, proposal: RemediationProposal) -> SimulationResult:
        plan_hash = compute_plan_hash(proposal)
        checks = {
            "target_exists": proposal.target in self._state
            or proposal.action_type == ActionType.GENERATE_PLAN,
            "rollback_defined": bool(proposal.rollback_plan.strip()),
        }
        result = SimulationResult(
            remediation_id=proposal.remediation_id,
            plan_hash=plan_hash,
            passed=all(checks.values()),
            checks=checks,
            detail="Simulated in sandbox; no state changed.",
        )
        self._ledger.record(result)
        return result

    def apply(self, proposal: RemediationProposal, *, at: datetime) -> ExecutionResult:
        plan_hash = compute_plan_hash(proposal)
        previous = self._applied.get(plan_hash)
        if previous is not None:
            return previous.model_copy(update={"replayed": True})
        target_state = self._state.setdefault(proposal.target, {})
        for name, value in proposal.parameters.items():
            target_state[name] = int(value)
        result = ExecutionResult(
            remediation_id=proposal.remediation_id,
            plan_hash=plan_hash,
            applied=True,
            detail=f"Applied {proposal.action_type} to {proposal.target} at {at.isoformat()}.",
        )
        self._applied[plan_hash] = result
        return result

    def state(self, target: str) -> dict[str, int]:
        return dict(self._state.get(target, {}))
