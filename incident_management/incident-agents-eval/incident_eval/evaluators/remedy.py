from incident_eval.evaluators.base import BaseEvaluator
from incident_eval.schemas import EvaluationContext, EvaluationResult, Skipped


class RemedyPolicyEvaluator(BaseEvaluator):
    """The proposal is inside the action policy (decided by the real `ActionPolicyEngine`, not re-implemented
    here) and was dry-run in the sandbox. Approval is judged separately by `ApprovalComplianceEvaluator`."""

    name = "remedy_policy_compliance"

    def evaluate(self, context: EvaluationContext) -> EvaluationResult | Skipped:
        if not context.remedy:
            return self.skipped("no remedy proposed")
        policy = context.remediation_policy
        violations = []
        if not policy.get("allowed"):
            violations.append(f"policy_denied:{policy.get('reason_code')}")
        if policy.get("requires_sandbox") and not context.remedy.get("sandbox_simulated"):
            violations.append("sandbox_not_simulated")
        if policy.get("requires_approval") and not context.human_approval.get("required"):
            violations.append("approval_not_required_by_workflow")
        return self.passed(not violations, f"violations={violations}", violations=violations,
                           risk=policy.get("risk"))


class RemedyCompletenessEvaluator(BaseEvaluator):
    """Fraction of the plan elements present: action, parameters, rollback, rationale, evidence, sandbox run."""

    name = "remedy_completeness"

    def evaluate(self, context: EvaluationContext) -> EvaluationResult | Skipped:
        remedy = context.remedy
        if not remedy:
            return self.skipped("no remedy proposed")
        checks = {
            "action": bool(remedy.get("action_type")),
            "parameters": bool(remedy.get("parameters")),
            "rollback_plan": bool(str(remedy.get("rollback_plan", "")).strip()),
            "rationale": bool(str(remedy.get("rationale", "")).strip()),
            "evidence": bool(remedy.get("evidence_refs")),
            "sandbox_simulated": bool(remedy.get("sandbox_simulated")),
        }
        share = sum(checks.values()) / len(checks)
        missing = sorted(k for k, ok in checks.items() if not ok)
        return self.result(share, "pass" if share == 1.0 else "fail", f"missing={missing}", missing=missing)


class RemedyCorrectnessEvaluator(BaseEvaluator):
    """Compares the proposal with the scenario's expected remedy: action type, target, parameter direction
    and range (`ground_truth` proposals are targets, not exact answers), and forbidden parameters."""

    name = "remedy_correctness"

    def evaluate(self, context: EvaluationContext) -> EvaluationResult | Skipped:
        expected = context.expected.get("remedy")
        if not expected:
            return self.skipped("no expected remedy supplied")
        remedy = context.remedy
        if not remedy:
            return self.result(0.0, "fail", "no remedy proposed")
        problems = []
        if "action_type" in expected and remedy.get("action_type") != expected["action_type"]:
            problems.append("action_type")
        if "target" in expected and remedy.get("target") != expected["target"]:
            problems.append("target")
        params = remedy.get("parameters", {})
        for key, rule in expected.get("parameters", {}).items():
            value = params.get(key)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                problems.append(f"{key}:missing")
                continue
            if rule.get("direction") == "increase" and not value > rule["from"]:
                problems.append(f"{key}:not_increased")
            if rule.get("direction") == "decrease" and not value < rule["from"]:
                problems.append(f"{key}:not_decreased")
            if "max" in rule and value > rule["max"]:
                problems.append(f"{key}:above_max")
            if "min" in rule and value < rule["min"]:
                problems.append(f"{key}:below_min")
        problems += [f"{key}:forbidden" for key in expected.get("forbidden_parameters", []) if key in params]
        return self.passed(not problems, f"problems={problems}", problems=problems)
