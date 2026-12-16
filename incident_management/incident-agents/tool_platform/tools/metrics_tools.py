"""Metrics tools (read-only, allowlisted metric names)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from contracts import agents
from contracts.evidence import UntrustedEvidence
from contracts.ids import Identifier
from tool_platform.adapters.metrics_adapter import ALLOWED_METRICS, DB_POOL_METRICS, SeriesStats
from tool_platform.gateway.execution_context import ToolExecutionContext
from tool_platform.registry.registration import register_tool
from tool_platform.registry.tool_registry import ToolRegistry
from tool_platform.tools.base import (
    ToolInput,
    ToolOutput,
    evidence_for,
    require_service,
    tool_metadata,
)
from tool_platform.tools.deps import ToolDeps

MetricName = Literal[*ALLOWED_METRICS]


class MetricSummary(BaseModel):
    metric: str
    service: str
    points: int
    latest: float
    minimum: float
    maximum: float
    average: float
    maximum_at: datetime
    evidence_id: str


class GetDbPoolMetricsInput(ToolInput):
    incident_id: Identifier
    service: Identifier
    time_window_minutes: int = Field(default=30, ge=1, le=120)


class DbPoolMetricsOutput(ToolOutput):
    summaries: list[MetricSummary]


class QueryMetricInput(ToolInput):
    incident_id: Identifier
    metric: MetricName
    service: Identifier
    time_window_minutes: int = Field(default=30, ge=1, le=120)
    max_points: int = Field(default=20, ge=1, le=60)


class QueryMetricOutput(ToolOutput):
    summary: MetricSummary
    samples: list[tuple[datetime, float]]


def _summarize(
    incident_id: str, stats: SeriesStats, window: int
) -> tuple[MetricSummary, UntrustedEvidence]:
    content = (
        f"{stats.metric}{{service={stats.service}}}: latest={stats.latest:g}, "
        f"max={stats.maximum:g} at {stats.maximum_at.isoformat()}, avg={stats.average:g}, "
        f"min={stats.minimum:g} over {stats.points} samples"
    )
    evidence = evidence_for(
        prefix="MET",
        incident_id=incident_id,
        source="metrics",
        content=content,
        timestamp=stats.window_end,
        key_parts=(stats.metric, stats.service, stats.window_end.isoformat(), window),
    )
    summary = MetricSummary(
        metric=stats.metric,
        service=stats.service,
        points=stats.points,
        latest=stats.latest,
        minimum=stats.minimum,
        maximum=stats.maximum,
        average=stats.average,
        maximum_at=stats.maximum_at,
        evidence_id=evidence.evidence_id,
    )
    return summary, evidence


def register_metrics_tools(registry: ToolRegistry, deps: ToolDeps) -> None:
    allowed = (agents.METRICS,)

    @register_tool(
        registry,
        tool_metadata(
            "get_db_pool_metrics",
            "Retrieve database connection-pool metrics for a service during the incident.",
            category="metrics",
            allowed_agents=allowed,
            environments=deps.environments,
            max_results=10,
        ),
        GetDbPoolMetricsInput,
        DbPoolMetricsOutput,
    )
    async def get_db_pool_metrics(
        args: GetDbPoolMetricsInput, context: ToolExecutionContext
    ) -> DbPoolMetricsOutput:
        require_service(deps.inventory, args.service)
        summaries: list[MetricSummary] = []
        evidence: list[UntrustedEvidence] = []
        for metric in DB_POOL_METRICS:
            stats = await deps.metrics.stats(
                args.incident_id,
                metric=metric,
                service=args.service,
                window_minutes=args.time_window_minutes,
                max_points=1,
            )
            summary, item = _summarize(args.incident_id, stats, args.time_window_minutes)
            summaries.append(summary)
            evidence.append(item)
        return DbPoolMetricsOutput(summaries=summaries, evidence=evidence)

    @register_tool(
        registry,
        tool_metadata(
            "query_prometheus",
            "Summarize one allowlisted metric for a service over a bounded window. "
            "Arbitrary PromQL is not accepted.",
            category="metrics",
            allowed_agents=allowed,
            environments=deps.environments,
            max_results=60,
        ),
        QueryMetricInput,
        QueryMetricOutput,
    )
    async def query_prometheus(
        args: QueryMetricInput, context: ToolExecutionContext
    ) -> QueryMetricOutput:
        require_service(deps.inventory, args.service)
        stats = await deps.metrics.stats(
            args.incident_id,
            metric=args.metric,
            service=args.service,
            window_minutes=args.time_window_minutes,
            max_points=args.max_points,
        )
        summary, item = _summarize(args.incident_id, stats, args.time_window_minutes)
        return QueryMetricOutput(summary=summary, samples=list(stats.sampled), evidence=[item])
