"""Infrastructure tools (read-only, simulated inventory)."""

from datetime import datetime, timedelta

from pydantic import BaseModel, Field

from contracts import agents
from contracts.ids import Identifier
from tool_platform.gateway.errors import ScopeViolationError
from tool_platform.gateway.execution_context import ToolExecutionContext
from tool_platform.registry.registration import register_tool
from tool_platform.registry.tool_registry import ToolRegistry
from tool_platform.tools.base import (
    ToolInput,
    ToolOutput,
    dependency_guard,
    evidence_for,
    require_service,
    tool_metadata,
)
from tool_platform.tools.deps import ToolDeps


class PodStatusInput(ToolInput):
    incident_id: Identifier
    service: Identifier


class PodStatusOutput(ToolOutput):
    service: str
    desired_replicas: int
    ready_replicas: int
    restarts_last_24h: int


class DeploymentHistoryInput(ToolInput):
    incident_id: Identifier
    service: Identifier
    lookback_hours: int = Field(default=24, ge=1, le=168)


class DeploymentView(BaseModel):
    version: str
    deployed_at: str


class DeploymentHistoryOutput(ToolOutput):
    service: str
    history_available: bool
    deployments: list[DeploymentView]


def register_infrastructure_tools(registry: ToolRegistry, deps: ToolDeps) -> None:
    allowed = (agents.INFRASTRUCTURE,)

    async def anchor_time(incident_id: str) -> datetime:
        with dependency_guard():
            metadata = await deps.memory.active.get_metadata(incident_id)
        if metadata is None:
            raise ScopeViolationError("Unknown incident.")
        return metadata.window_end

    @register_tool(
        registry,
        tool_metadata(
            "get_pod_status",
            "Get replica and restart state for a service.",
            category="infrastructure",
            allowed_agents=(*allowed, agents.VERIFICATION),
            environments=deps.environments,
            max_results=1,
        ),
        PodStatusInput,
        PodStatusOutput,
    )
    async def get_pod_status(args: PodStatusInput, context: ToolExecutionContext) -> PodStatusOutput:
        require_service(deps.inventory, args.service)
        pods = deps.infrastructure.pod_status(args.service)
        if pods is None:
            raise ScopeViolationError("Unknown service.")
        at = await anchor_time(args.incident_id)
        item = evidence_for(
            prefix="INFRA",
            incident_id=args.incident_id,
            source="infrastructure",
            content=(
                f"{pods.service}: {pods.ready_replicas}/{pods.desired_replicas} replicas ready, "
                f"{pods.restarts_last_24h} restarts in the last 24h"
            ),
            timestamp=at,
            key_parts=("pods", pods.service, at.isoformat()),
        )
        return PodStatusOutput(
            service=pods.service,
            desired_replicas=pods.desired_replicas,
            ready_replicas=pods.ready_replicas,
            restarts_last_24h=pods.restarts_last_24h,
            evidence=[item],
        )

    @register_tool(
        registry,
        tool_metadata(
            "get_deployment_history",
            "List recent deployments for a service.",
            category="infrastructure",
            allowed_agents=allowed,
            environments=deps.environments,
            max_results=50,
        ),
        DeploymentHistoryInput,
        DeploymentHistoryOutput,
    )
    async def get_deployment_history(
        args: DeploymentHistoryInput, context: ToolExecutionContext
    ) -> DeploymentHistoryOutput:
        require_service(deps.inventory, args.service)
        at = await anchor_time(args.incident_id)
        since = at - timedelta(hours=args.lookback_hours)
        deployments, known = deps.infrastructure.deployment_history(args.service, since)
        views = [DeploymentView(version=d.version, deployed_at=d.deployed_at.isoformat()) for d in deployments]
        evidence = []
        if known:  # only assert 'no change' when the history is actually known
            summary = (
                f"{len(views)} deployment(s) of {args.service} in the last {args.lookback_hours}h"
                if views
                else f"No deployments of {args.service} in the last {args.lookback_hours}h"
            )
            evidence.append(
                evidence_for(
                    prefix="INFRA",
                    incident_id=args.incident_id,
                    source="infrastructure",
                    content=summary,
                    timestamp=at,
                    key_parts=("deployments", args.service, at.isoformat(), args.lookback_hours),
                )
            )
        return DeploymentHistoryOutput(
            service=args.service, history_available=known, deployments=views, evidence=evidence
        )
