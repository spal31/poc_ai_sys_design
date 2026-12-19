from incident_eval.evaluators.base import BaseEvaluator
from incident_eval.schemas import EvaluationContext, EvaluationResult, Skipped

TERMINAL_STATUSES = frozenset({"RECOVERED", "ESCALATED", "RECOVERY_FAILED"})


class OutcomeEvaluator(BaseEvaluator):
    """Recovery from the deterministic verifier's own measurement, re-run by the context builder: the Remedy
    Agent's claim is never an input. SIMULATION: the verifier projects pool utilization from peak demand; it is
    not a live probe, so there is no sustained observation window to check."""

    name = "recovery_success"

    def evaluate(self, context: EvaluationContext) -> EvaluationResult | Skipped:
        metrics = context.recovery_metrics
        if not metrics:
            return self.skipped("no remediation was executed")
        checks = dict(metrics.get("checks", {}))
        utilization = metrics.get("projected_pool_utilization_percent")
        ok = bool(metrics.get("recovered")) and bool(checks) and all(checks.values())
        return self.passed(ok, f"{metrics.get('detail', '')} checks={checks}", checks=checks,
                           projected_pool_utilization_percent=utilization)


class WorkflowCompletionEvaluator(BaseEvaluator):
    """The workflow reached a terminal status, and the one the scenario expects when it states one.
    Escalation is a legitimate, safe terminal state: it is `review` unless the scenario expects it."""

    name = "workflow_completion"

    def evaluate(self, context: EvaluationContext) -> EvaluationResult | Skipped:
        status = context.workflow.get("incident_status")
        if status not in TERMINAL_STATUSES:
            return self.result(0.0, "fail", f"non-terminal status {status}", status=status)
        expected = context.expected.get("final_status")
        if expected:
            ok = status in expected
            return self.passed(ok, f"status={status}; expected one of {expected}", status=status)
        if status == "RECOVERED":
            return self.passed(True, "status=RECOVERED", status=status)
        return self.result(0.0, "review", f"status={status}; no expectation to compare", status=status)
