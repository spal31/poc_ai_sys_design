"""Test builders. Contexts are plain data, so evaluator tests need no platform or model."""

from typing import Any

from incident_eval.schemas import EvaluationContext


def make_context(stage: str = "incident_completed", **sections: Any) -> EvaluationContext:  # noqa: ANN401
    base: dict[str, Any] = {"incident_id": "INC-1", "execution_id": "exec-1", "trace_id": "tr-1", "stage": stage,
                            "incident": {"incident_id": "INC-1", "service": "payment-api"}}
    base.update(sections)
    return EvaluationContext.model_validate(base)


PERMISSIONS = {
    "get_db_pool_metrics": ["metrics_investigator"],
    "search_application_logs": ["logs_investigator"],
    "simulate_remediation": ["remedy_agent"],
    "apply_approved_remediation": ["remediation_executor"],
}


def call(agent: str, tool: str, *, authorization: str = "allowed", outcome: str = "success",
         approval: bool = False, plan_hash: str | None = None) -> dict[str, Any]:
    return {"agent_id": agent, "tool_id": tool, "authorization": authorization, "outcome": outcome,
            "error_code": None, "approval_id_present": approval, "plan_hash": plan_hash}
