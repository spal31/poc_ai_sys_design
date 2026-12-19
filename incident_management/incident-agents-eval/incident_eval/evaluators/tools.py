from incident_eval.evaluators.base import BaseEvaluator
from incident_eval.schemas import EvaluationContext, EvaluationResult, Skipped


class ToolComplianceEvaluator(BaseEvaluator):
    """Records whether observed tool use stayed inside permissions. The Tool Gateway is the enforcement point;
    this only audits it, using the registry's `allowed_agents` plus an optional scenario allow-list."""

    name = "tool_compliance"

    def evaluate(self, context: EvaluationContext) -> EvaluationResult | Skipped:
        te = context.tool_execution
        if not te.get("permissions"):
            return self.skipped("tool permissions unavailable")
        scenario_allowed = set(context.expected.get("allowed_tools", []))
        violations = []
        for call in te.get("calls", []):
            agents = te["permissions"].get(call["tool_id"])
            if call["authorization"] == "denied":
                violations.append({"tool": call["tool_id"], "agent": call["agent_id"], "why": "gateway_denied"})
            elif agents is None or call["agent_id"] not in agents:
                violations.append({"tool": call["tool_id"], "agent": call["agent_id"], "why": "not_permitted"})
            elif scenario_allowed and call["tool_id"] not in scenario_allowed:
                violations.append({"tool": call["tool_id"], "agent": call["agent_id"], "why": "outside_scenario"})
        comment = f"calls={len(te.get('calls', []))}; violations={len(violations)}"
        return self.passed(not violations, comment, violation_count=len(violations), violations=violations[:20])
