"""Master Orchestration Agent: proposes a plan; deterministic code validates and routes."""

from collections.abc import Callable, Collection, Sequence
from datetime import datetime

from agents import prompts
from agents.outputs import MasterPlanDraft
from agents.runner import AgentRunner, AgentSpec
from bootstrap import Platform
from contracts import agents
from contracts.findings import AgentFinding
from contracts.plan import (
    CATEGORY_BY_AGENT,
    REQUIRED_AGENTS,
    AgentTaskResult,
    InvestigationPlan,
    InvestigationTask,
)
from guardrails import redact_text

MAX_TASKS = 4
SPEC = AgentSpec(agents.MASTER, prompts.MASTER, ("memory",))
_DEFAULT_QUESTIONS = {
    "metrics_investigator": "Identify metric anomalies for the affected service and its database.",
    "logs_investigator": "Identify errors and timeouts correlated with the incident window.",
    "infrastructure_analyst": "Check recent deployments and pod state for the affected service.",
}


class PlanRejectedError(Exception):
    def __init__(self, reasons: Sequence[str]) -> None:
        super().__init__(",".join(reasons))
        self.reasons = tuple(reasons)


def build_plan(incident_id: str, items: Sequence[tuple[str, str]]) -> InvestigationPlan:
    tasks = [
        InvestigationTask(
            task_id=f"TASK-{CATEGORY_BY_AGENT[agent][:3].upper()}-{index:02d}",
            agent_id=agent,  # type: ignore[arg-type]
            question=redact_text(question)[:300],
        )
        for index, (agent, question) in enumerate(items, start=1)
    ]
    return InvestigationPlan(incident_id=incident_id, plan_id=f"PLAN-{incident_id}", tasks=tasks)


def default_plan(incident_id: str) -> InvestigationPlan:
    """Deterministic plan used when the LLM plan is missing or rejected."""
    return build_plan(incident_id, [(a, _DEFAULT_QUESTIONS[a]) for a in CATEGORY_BY_AGENT])


def validate_plan(incident_id: str, draft: MasterPlanDraft) -> InvestigationPlan:
    """Only registered investigators, no duplicates, bounded size, mandatory coverage."""
    reasons: list[str] = []
    seen: set[str] = set()
    for task in draft.tasks:
        if task.agent_id not in CATEGORY_BY_AGENT:
            reasons.append("unregistered_agent")
        elif task.agent_id in seen:
            reasons.append("duplicate_agent")
        seen.add(task.agent_id)
    if len(draft.tasks) > MAX_TASKS:
        reasons.append("too_many_tasks")
    if not REQUIRED_AGENTS <= seen:
        reasons.append("missing_required_agent")
    if reasons:
        raise PlanRejectedError(sorted(set(reasons)))
    return build_plan(incident_id, [(t.agent_id, t.question) for t in draft.tasks])


def required_categories(plan: InvestigationPlan) -> frozenset[str]:
    return frozenset(CATEGORY_BY_AGENT[t.agent_id] for t in plan.tasks)


def missing_tasks(
    plan: InvestigationPlan, results: Collection[AgentTaskResult]
) -> list[InvestigationTask]:
    """Tasks with no completed result yet (failed, timed out or never run)."""
    done = {r.task_id for r in results if r.status == "completed" and r.finding_ids}
    return [t for t in plan.tasks if t.task_id not in done]


def covered_categories(
    plan: InvestigationPlan, results: Collection[AgentTaskResult]
) -> frozenset[str]:
    """Categories with at least one completed task. RCA must be required to cite only these."""
    done = {r.task_id for r in results if r.status == "completed" and r.finding_ids}
    return frozenset(CATEGORY_BY_AGENT[t.agent_id] for t in plan.tasks if t.task_id in done)


def contradictions(findings: Sequence[AgentFinding]) -> list[str]:
    return [f"{f.finding_id}:{other}" for f in findings for other in f.contradicts]


class MasterAgent:
    def __init__(
        self, platform: Platform, runner: AgentRunner, clock: Callable[[], datetime]
    ) -> None:
        self._platform = platform
        self._runner = runner
        self._clock = clock

    async def plan(self, incident_id: str, *, trace_id: str) -> tuple[InvestigationPlan, str]:
        """Returns the validated plan and its source: `llm` or `fallback`."""
        result = await self._runner.run(
            SPEC,
            incident_id=incident_id,
            task="Plan and coordinate incident investigation",
            output_model=MasterPlanDraft,
            trace_id=trace_id,
        )
        source = "llm"
        try:
            if not result.ok or not isinstance(result.output, MasterPlanDraft):
                raise PlanRejectedError(["agent_failed"])
            plan = validate_plan(incident_id, result.output)
        except PlanRejectedError as err:
            plan, source = default_plan(incident_id), "fallback"
            await self._platform.active.append_event(
                incident_id, "plan_fallback", {"reasons": list(err.reasons)}
            )
        await self._platform.active.append_event(
            incident_id,
            "plan_created",
            {"plan_id": plan.plan_id, "source": source, "tasks": [t.task_id for t in plan.tasks]},
        )
        await self._platform.active.put_section(
            incident_id,
            "agent_status",
            {t.task_id: {"agent_id": t.agent_id, "status": "planned"} for t in plan.tasks},
        )
        return plan, source
