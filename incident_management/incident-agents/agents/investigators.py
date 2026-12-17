"""Metrics, Logs and Infrastructure investigators share one grounded-finding pipeline."""

from collections.abc import Callable
from datetime import datetime

from agents import prompts
from agents.outputs import InvestigationOutput
from agents.result import FailureCode
from agents.runner import AgentRunner, AgentSpec
from bootstrap import Platform
from contracts.plan import CATEGORY_BY_AGENT, AgentTaskResult, InvestigationTask
from memory.errors import (
    CapacityExceededError,
    FindingRejectedError,
    MemoryStoreError,
    MemoryUnavailableError,
    VersionConflictError,
)

# The runner persists findings and the summary after validating them against this run's
# evidence, so the model is not offered these write tools (two writers caused id conflicts).
_RUNNER_OWNED_TOOLS = ("save_agent_finding", "save_agent_summary")
_CATEGORIES = {
    "metrics_investigator": ("metrics", "memory"),
    "logs_investigator": ("logs", "memory"),
    "infrastructure_analyst": ("infrastructure", "memory"),
}
SPECS = {
    agent: AgentSpec(agent, prompts.INVESTIGATOR_BY_AGENT[agent], cats, excluded_tools=_RUNNER_OWNED_TOOLS)
    for agent, cats in _CATEGORIES.items()
}


class InvestigatorAgent:
    def __init__(
        self, platform: Platform, runner: AgentRunner, clock: Callable[[], datetime]
    ) -> None:
        self._platform = platform
        self._runner = runner
        self._clock = clock

    async def run_task(
        self, incident_id: str, task: InvestigationTask, *, trace_id: str
    ) -> AgentTaskResult:
        def outcome(status: str, code: str | None = None, ids: list[str] | None = None) -> AgentTaskResult:
            return AgentTaskResult(
                task_id=task.task_id, agent_id=task.agent_id,
                status=status,  # type: ignore[arg-type]
                finding_ids=ids or [], error_code=code,
            )

        result = await self._runner.run(
            SPECS[task.agent_id],
            incident_id=incident_id,
            task=task.question,
            output_model=InvestigationOutput,
            trace_id=trace_id,
        )
        if not result.ok or not isinstance(result.output, InvestigationOutput):
            code = result.failure.code if result.failure else FailureCode.INVALID_OUTPUT
            return outcome("timed_out" if code is FailureCode.TIMEOUT else "failed", code.value)

        metadata = await self._platform.active.get_metadata(incident_id)
        if metadata is None:
            return outcome("failed", FailureCode.CONTEXT_UNAVAILABLE.value)
        category = CATEGORY_BY_AGENT[task.agent_id]
        saved: list[str] = []
        for draft in result.output.findings:
            # Ground every citation in this run's tool results; drop what cannot be grounded.
            refs = [r for r in draft.evidence_refs if r in result.evidence_ids]
            if draft.category != category or not refs:
                continue
            try:
                finding = await self._platform.memory_service.save_finding(
                    agent_id=task.agent_id,
                    incident_id=incident_id,
                    service=metadata.service,
                    category=draft.category,
                    observation=draft.observation,
                    evidence_refs=refs,
                    confidence=draft.confidence,
                    contradicts=draft.contradicts,
                )
            except (FindingRejectedError, VersionConflictError):
                # Rejected, or a different finding already holds this id (first write wins):
                # neither is a store outage, so it must not escape as one.
                continue
            except (MemoryUnavailableError, CapacityExceededError):
                return outcome("failed", FailureCode.CONTEXT_UNAVAILABLE.value)
            saved.append(finding.finding_id)
        if not saved:
            return outcome("failed", FailureCode.UNGROUNDED_OUTPUT.value)
        await self._save_summary(incident_id, task.agent_id, result.output.summary)
        return outcome("completed", None, saved)

    async def _save_summary(self, incident_id: str, agent_id: str, summary: str) -> None:
        if not summary:
            return
        try:
            current = await self._platform.active.get_agent_summary(agent_id, incident_id)
            await self._platform.memory_service.save_agent_summary(
                agent_id=agent_id, incident_id=incident_id, text=summary,
                expected_version=current.version if current else 0,
            )
        except MemoryStoreError:  # best-effort: a summary must not fail the task
            return
