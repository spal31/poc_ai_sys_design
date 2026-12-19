"""Deterministic stand-in for the LLM so offline evaluation runs in CI without a provider.

It follows the happy path for db-pool-exhaustion only (the same script the agents' own workflow tests use) and
still goes through the real Tool Gateway, guardrails, approval and executor. It exercises the *pipeline and the
evaluators*; it says nothing about LLM quality. Quality measurements need a real model (`--model llm`)."""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from agents import prompts
from agents.outputs import (
    FindingDraft,
    InvestigationOutput,
    MasterPlanDraft,
    PlannedTask,
    RcaDraft,
    RemedyDraft,
)
from bootstrap import Platform
from llm import ModelRun, ToolLike
from pydantic import BaseModel

Handler = Callable[[dict[str, ToolLike]], Awaitable[BaseModel]]


class _Recorder:
    def __init__(self, tool: ToolLike, sink: set[str]) -> None:
        self._tool, self._sink = tool, sink

    async def __call__(self, **arguments: Any) -> dict[str, Any]:  # noqa: ANN401
        result = await self._tool.ainvoke(arguments)
        self._sink.update(result.get("evidence_ids") or [])
        return result


class ScriptedModel:
    def __init__(self, handlers: dict[str, Handler]) -> None:
        self.handlers = handlers

    async def run(self, *, system_prompt: str, user_prompt: str, tools: Sequence[ToolLike],
                  output_model: type[Any], max_steps: int, prompt_ref: Any = None) -> ModelRun[Any]:  # noqa: ANN401
        sink: set[str] = set()
        bound = {t.name: _Recorder(t, sink) for t in tools}
        output = await self.handlers[system_prompt](bound)  # type: ignore[arg-type]
        return ModelRun(output=output, evidence_ids=frozenset(sink), tool_calls=len(sink))


def db_pool_handlers(platform: Platform, incident_id: str, *, pool_size: int = 20) -> dict[str, Handler]:
    async def master(_: dict[str, Any]) -> BaseModel:
        return MasterPlanDraft(tasks=[
            PlannedTask(agent_id="metrics_investigator", question="Find metric anomalies"),
            PlannedTask(agent_id="logs_investigator", question="Find errors in the window"),
            PlannedTask(agent_id="infrastructure_analyst", question="Check deployments")])

    async def metrics(t: dict[str, Any]) -> BaseModel:
        r = await t["get_db_pool_metrics"](service="payment-service", time_window_minutes=30)
        return InvestigationOutput(summary="pool saturated", findings=[FindingDraft(
            category="metrics", observation="DB pool utilization reached 100% and requests queued",
            evidence_refs=r["evidence_ids"][:3], confidence=0.9)])

    async def logs(t: dict[str, Any]) -> BaseModel:
        r = await t["search_application_logs"](
            service="payment-service", level="ERROR", contains="acquire database connection", limit=5)
        return InvestigationOutput(summary="timeouts", findings=[FindingDraft(
            category="logs", observation="Database connection acquisition timeouts",
            evidence_refs=r["evidence_ids"][:3], confidence=0.9)])

    async def infra(t: dict[str, Any]) -> BaseModel:
        r = await t["get_deployment_history"](service="payment-service")
        return InvestigationOutput(summary="no deploys", findings=[FindingDraft(
            category="infrastructure", observation="No recent deployment change",
            evidence_refs=r["evidence_ids"], confidence=0.9)])

    async def rca(_: dict[str, Any]) -> BaseModel:
        findings = await platform.active.list_findings(incident_id)
        return RcaDraft(
            root_cause="Database connection pool exhaustion caused latency and acquisition timeouts.",
            supporting_finding_ids=[f.finding_id for f in findings],
            supporting_evidence=sorted({e for f in findings for e in f.evidence_refs}), confidence=0.85)

    async def remedy(_: dict[str, Any]) -> BaseModel:
        report = await platform.active.get_rca(incident_id)
        assert report is not None
        return RemedyDraft(
            action_type="update_config", target="payment-service",
            parameters={"pool_max_connections": pool_size},
            rollback_plan="restore pool_max_connections=10",
            rationale="Pool of 10 is saturated by 64 workers plus the batch; raise it within policy.",
            evidence_refs=report.supporting_evidence[:1])

    return {prompts.MASTER: master, prompts.METRICS: metrics, prompts.LOGS: logs,
            prompts.INFRASTRUCTURE: infra, prompts.RCA: rca, prompts.REMEDY: remedy}
