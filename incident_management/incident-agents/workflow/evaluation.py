"""Hook that lets an evaluation layer observe stage completions without controlling the workflow.

The workflow knows only this protocol. The implementation lives in `incident-agents-eval/`, so agents
never import evaluation code. An evaluation sink is read-only with respect to workflow state: it cannot
authorize, block, retry or change anything, and a failing or slow sink is logged and ignored.
"""

import asyncio
import logging
from collections.abc import Mapping
from typing import Any, Final, Protocol

logger = logging.getLogger(__name__)

EVALUATION_EMIT_TIMEOUT_SECONDS: Final = 5.0

# Stage names follow the evaluation HLD (section 13).
INVESTIGATION_COMPLETED: Final = "investigation_completed"
RCA_COMPLETED: Final = "rca_completed"
REMEDY_PLAN_GENERATED: Final = "remedy_plan_generated"
REMEDIATION_COMPLETED: Final = "remediation_completed"
VERIFICATION_COMPLETED: Final = "verification_completed"
INCIDENT_COMPLETED: Final = "incident_completed"


class EvaluationSink(Protocol):
    async def stage_completed(
        self, stage: str, state: Mapping[str, Any], *, langfuse_trace_id: str | None
    ) -> None:
        """Persist a snapshot for `stage` quickly. Heavy evaluation belongs in a separate worker."""
        ...


def stage_for_node(node: str, update: Mapping[str, Any]) -> str | None:
    """The evaluation stage a node's successful update completes, if any."""
    if node == "validate_findings" and update.get("route") == "rca_agent":
        return INVESTIGATION_COMPLETED
    if node == "rca_agent" and update.get("rca_status") == "validated":
        return RCA_COMPLETED
    if node == "remedy_agent" and update.get("remedy_status") == "ready":
        return REMEDY_PLAN_GENERATED
    if node == "executor":
        return REMEDIATION_COMPLETED
    if node == "recovery_verify":
        return VERIFICATION_COMPLETED
    return None


async def emit_stage(
    sink: EvaluationSink | None, stage: str, state: Mapping[str, Any], *, langfuse_trace_id: str | None
) -> None:
    """Never raises (except cancellation): evaluation must not change workflow behaviour."""
    if sink is None:
        return
    try:
        await asyncio.wait_for(
            sink.stage_completed(stage, state, langfuse_trace_id=langfuse_trace_id),
            EVALUATION_EMIT_TIMEOUT_SECONDS,
        )
    except Exception as err:  # noqa: BLE001 - intentional boundary: log the type only, never the message
        logger.warning("evaluation_emit_failed stage=%s error=%s", stage, type(err).__name__)
