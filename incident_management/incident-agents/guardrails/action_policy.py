"""Deterministic action policy for remediation proposals."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from contracts.actions import ActionType, RemediationProposal


class ActionRisk(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class ActionRule:
    risk: ActionRisk
    requires_sandbox: bool
    requires_approval: bool
    allowed_parameters: Mapping[str, tuple[float, float]]
    """parameter name -> inclusive numeric range. Exactly the listed parameters are required."""


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    risk: ActionRisk
    requires_sandbox: bool
    requires_approval: bool
    reason_code: str


ALLOWED_ENVIRONMENTS = frozenset({"simulator"})

# Read/plan actions have nothing to execute; the executor tool refuses them.
NON_EXECUTABLE_ACTIONS = frozenset({ActionType.READ_POD_STATUS, ActionType.GENERATE_PLAN})

DEFAULT_RULES: Mapping[str, ActionRule] = {
    ActionType.READ_POD_STATUS: ActionRule(ActionRisk.LOW, False, False, {}),
    ActionType.GENERATE_PLAN: ActionRule(ActionRisk.LOW, False, False, {}),
    ActionType.RESTART_POD: ActionRule(ActionRisk.MEDIUM, True, True, {}),
    ActionType.SCALE_REPLICAS: ActionRule(ActionRisk.HIGH, True, True, {"replicas": (1, 10)}),
    ActionType.UPDATE_CONFIG: ActionRule(
        ActionRisk.HIGH, True, True, {"pool_max_connections": (1, 50)}
    ),
    ActionType.DELETE_RESOURCE: ActionRule(ActionRisk.BLOCKED, True, True, {}),
}


class ActionPolicyEngine:
    """Allowlist policy: unknown actions, environments and parameters are denied."""

    def __init__(self, rules: Mapping[str, ActionRule] = DEFAULT_RULES) -> None:
        self._rules = dict(rules)

    def evaluate(self, proposal: RemediationProposal) -> PolicyDecision:
        rule = self._rules.get(proposal.action_type)
        if rule is None:
            return self._deny(ActionRisk.BLOCKED, "unknown_action")
        if rule.risk is ActionRisk.BLOCKED:
            return self._deny(rule.risk, "action_blocked")
        if proposal.environment not in ALLOWED_ENVIRONMENTS:
            return self._deny(rule.risk, "environment_not_allowed")
        if not self._parameters_valid(rule, proposal):
            return self._deny(rule.risk, "invalid_parameters")
        return PolicyDecision(
            allowed=True,
            risk=rule.risk,
            requires_sandbox=rule.requires_sandbox,
            requires_approval=rule.requires_approval,
            reason_code="allowed",
        )

    @staticmethod
    def _parameters_valid(rule: ActionRule, proposal: RemediationProposal) -> bool:
        if set(proposal.parameters) != set(rule.allowed_parameters):
            return False  # missing or unexpected parameters
        for name, value in proposal.parameters.items():
            bounds = rule.allowed_parameters.get(name)
            if bounds is None or isinstance(value, (bool, str, float)):
                return False
            if not bounds[0] <= value <= bounds[1]:
                return False
        return True

    @staticmethod
    def _deny(risk: ActionRisk, reason_code: str) -> PolicyDecision:
        return PolicyDecision(False, risk, True, True, reason_code)
