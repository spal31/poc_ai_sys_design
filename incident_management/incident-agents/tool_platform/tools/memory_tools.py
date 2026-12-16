"""Memory tools: scoped reads of active/durable memory and validated writes.

Service and incident scope come from trusted metadata and context, never from
LLM arguments.
"""

from typing import Any, Literal

from pydantic import BaseModel, Field

from contracts import agents
from contracts.findings import AgentFinding, FindingCategory
from contracts.ids import Identifier
from contracts.incident import IncidentMetadata
from contracts.rca import RcaReport
from memory.errors import CapacityExceededError, FindingRejectedError, VersionConflictError
from memory.schemas import IncidentEvent, KnowledgeRecord, RemediationRecord
from tool_platform.gateway.errors import InvalidArgumentsError, ScopeViolationError, ToolExecutionError
from tool_platform.gateway.execution_context import ToolExecutionContext
from tool_platform.registry.registration import register_tool
from tool_platform.registry.tool_metadata import RiskLevel, ToolMetadata
from tool_platform.registry.tool_registry import ToolRegistry
from tool_platform.tools.base import ToolInput, ToolOutput, dependency_guard, tool_metadata
from tool_platform.tools.deps import ToolDeps

_EXCERPT_CHARS = 1500


class IncidentScopedInput(ToolInput):
    incident_id: Identifier


class IncidentContextOutput(ToolOutput):
    metadata: IncidentMetadata
    context: dict[str, Any] | None
    summary: str | None


class RecentFindingsInput(IncidentScopedInput):
    category: FindingCategory | None = None
    limit: int = Field(default=10, ge=1, le=20)


class FindingsOutput(ToolOutput):
    findings: list[AgentFinding]


class SummaryOutput(ToolOutput):
    text: str | None
    version: int


class TimelineInput(IncidentScopedInput):
    limit: int = Field(default=20, ge=1, le=50)


class TimelineOutput(ToolOutput):
    events: list[IncidentEvent]


class SearchHistoryInput(IncidentScopedInput):
    query: str = Field(min_length=1, max_length=200)
    category: str | None = Field(default=None, max_length=32)
    limit: int = Field(default=5, ge=1, le=5)


class HistoricalIncidentsOutput(ToolOutput):
    records: list[KnowledgeRecord]


class SearchRcaInput(IncidentScopedInput):
    query: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=3, ge=1, le=5)


class RcaSearchOutput(ToolOutput):
    reports: list[RcaReport]


class SearchRunbooksInput(IncidentScopedInput):
    query: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=3, ge=1, le=3)


class RunbookView(BaseModel):
    runbook_id: str
    title: str
    services: tuple[str, ...]
    excerpt: str


class RunbooksOutput(ToolOutput):
    runbooks: list[RunbookView]


class RemediationHistoryInput(IncidentScopedInput):
    action_type: str | None = Field(default=None, max_length=64)
    limit: int = Field(default=10, ge=1, le=10)


class RemediationHistoryOutput(ToolOutput):
    records: list[RemediationRecord]


class SaveFindingInput(IncidentScopedInput):
    category: FindingCategory
    observation: str = Field(min_length=1, max_length=2000)
    evidence_refs: list[Identifier] = Field(min_length=1, max_length=20)
    confidence: float = Field(ge=0.0, le=1.0)
    contradicts: list[Identifier] = Field(default_factory=list, max_length=20)


class SaveFindingOutput(ToolOutput):
    finding_id: str
    validation_status: Literal["pending", "validated", "rejected"]


class SaveSummaryInput(IncidentScopedInput):
    text: str = Field(min_length=1, max_length=2000)
    expected_version: int = Field(ge=0)


def register_memory_tools(registry: ToolRegistry, deps: ToolDeps) -> None:
    mem = deps.memory
    reasoning = agents.REASONING_AGENTS
    investigators = (agents.MASTER, *agents.INVESTIGATORS)

    def meta(
        tool_id: str, description: str, allowed: tuple[str, ...], max_results: int = 20
    ) -> ToolMetadata:
        return tool_metadata(
            tool_id,
            description,
            category="memory",
            allowed_agents=allowed,
            environments=deps.environments,
            max_results=max_results,
        )

    async def metadata_for(incident_id: str) -> IncidentMetadata:
        with dependency_guard():
            found = await mem.active.get_metadata(incident_id)
        if found is None:
            raise ScopeViolationError("Unknown incident.")
        return found

    @register_tool(
        registry,
        meta("get_incident_context", "Read current incident details.", reasoning),
        IncidentScopedInput,
        IncidentContextOutput,
    )
    async def get_incident_context(
        args: IncidentScopedInput, context: ToolExecutionContext
    ) -> IncidentContextOutput:
        metadata = await metadata_for(args.incident_id)
        with dependency_guard():
            working = await mem.active.get_section(args.incident_id, "context")
            summary = await mem.active.get_summary(args.incident_id)
        return IncidentContextOutput(
            metadata=metadata, context=working, summary=None if summary is None else summary.text
        )

    @register_tool(
        registry,
        meta(
            "get_recent_findings",
            "Read current validated findings for this incident.",
            (*investigators, agents.RCA, agents.REMEDY, agents.VERIFICATION),
        ),
        RecentFindingsInput,
        FindingsOutput,
    )
    async def get_recent_findings(
        args: RecentFindingsInput, context: ToolExecutionContext
    ) -> FindingsOutput:
        with dependency_guard():
            findings = await mem.active.list_findings(args.incident_id)
        if args.category is not None:
            findings = [f for f in findings if f.category == args.category]
        return FindingsOutput(findings=findings[-args.limit :])

    @register_tool(
        registry,
        meta("get_agent_summary", "Read your own prior working summary.", reasoning),
        IncidentScopedInput,
        SummaryOutput,
    )
    async def get_agent_summary(
        args: IncidentScopedInput, context: ToolExecutionContext
    ) -> SummaryOutput:
        with dependency_guard():
            summary = await mem.active.get_agent_summary(context.agent_id, args.incident_id)
        return SummaryOutput(
            text=None if summary is None else summary.text,
            version=0 if summary is None else summary.version,
        )

    @register_tool(
        registry,
        meta("get_incident_timeline", "Read recent incident events.", reasoning),
        TimelineInput,
        TimelineOutput,
    )
    async def get_incident_timeline(args: TimelineInput, context: ToolExecutionContext) -> TimelineOutput:
        with dependency_guard():
            events = await mem.active.list_events(args.incident_id, args.limit)
        return TimelineOutput(events=events)

    @register_tool(
        registry,
        meta(
            "search_historical_incidents",
            "Search validated historical incidents for the same service.",
            (*investigators, agents.RCA),
            max_results=5,
        ),
        SearchHistoryInput,
        HistoricalIncidentsOutput,
    )
    async def search_historical_incidents(
        args: SearchHistoryInput, context: ToolExecutionContext
    ) -> HistoricalIncidentsOutput:
        metadata = await metadata_for(args.incident_id)
        with dependency_guard():
            records = await mem.durable.search_knowledge(
                service=metadata.service,
                category=args.category,
                query=args.query,
                limit=args.limit,
                exclude_incident_id=args.incident_id,
            )
        return HistoricalIncidentsOutput(records=records)

    @register_tool(
        registry,
        meta(
            "search_validated_rca",
            "Retrieve validated historical RCA reports for the same service.",
            (agents.MASTER, agents.RCA, agents.REMEDY),
            max_results=5,
        ),
        SearchRcaInput,
        RcaSearchOutput,
    )
    async def search_validated_rca(
        args: SearchRcaInput, context: ToolExecutionContext
    ) -> RcaSearchOutput:
        metadata = await metadata_for(args.incident_id)
        with dependency_guard():
            reports = await mem.durable.search_rca(
                service=metadata.service,
                query=args.query,
                limit=args.limit,
                exclude_incident_id=args.incident_id,
            )
        return RcaSearchOutput(reports=reports)

    @register_tool(
        registry,
        meta("search_runbooks", "Retrieve relevant runbooks.", (agents.REMEDY,), max_results=3),
        SearchRunbooksInput,
        RunbooksOutput,
    )
    async def search_runbooks(
        args: SearchRunbooksInput, context: ToolExecutionContext
    ) -> RunbooksOutput:
        metadata = await metadata_for(args.incident_id)
        with dependency_guard():
            found = await mem.durable.search_runbooks(
                service=metadata.service, query=args.query, limit=args.limit
            )
        return RunbooksOutput(
            runbooks=[
                RunbookView(
                    runbook_id=r.runbook_id,
                    title=r.title,
                    services=r.services,
                    excerpt=r.body[:_EXCERPT_CHARS],
                )
                for r in found
            ]
        )

    @register_tool(
        registry,
        meta(
            "get_remediation_history",
            "Retrieve past remediation outcomes for the same service.",
            (agents.REMEDY, agents.VERIFICATION),
            max_results=10,
        ),
        RemediationHistoryInput,
        RemediationHistoryOutput,
    )
    async def get_remediation_history(
        args: RemediationHistoryInput, context: ToolExecutionContext
    ) -> RemediationHistoryOutput:
        metadata = await metadata_for(args.incident_id)
        with dependency_guard():
            records = await mem.durable.remediation_history(
                service=metadata.service, action_type=args.action_type, limit=args.limit
            )
        return RemediationHistoryOutput(records=records)

    @register_tool(
        registry,
        tool_metadata(
            "save_agent_finding",
            "Publish a structured, evidence-linked finding.",
            category="memory",
            allowed_agents=(*agents.INVESTIGATORS, agents.RCA),
            environments=deps.environments,
            max_results=1,
            read_only=False,
            risk_level=RiskLevel.LOW,
        ),
        SaveFindingInput,
        SaveFindingOutput,
    )
    async def save_agent_finding(
        args: SaveFindingInput, context: ToolExecutionContext
    ) -> SaveFindingOutput:
        metadata = await metadata_for(args.incident_id)
        try:
            with dependency_guard():
                finding = await mem.service.save_finding(
                    agent_id=context.agent_id,  # trusted identity, not an LLM argument
                    incident_id=args.incident_id,
                    service=metadata.service,
                    category=args.category,
                    observation=args.observation,
                    evidence_refs=list(args.evidence_refs),
                    confidence=args.confidence,
                    contradicts=list(args.contradicts),
                )
        except FindingRejectedError as err:
            raise InvalidArgumentsError(str(err)) from err
        except CapacityExceededError as err:
            raise ToolExecutionError("Finding limit reached for this incident.") from err
        except VersionConflictError as err:
            raise ToolExecutionError("A conflicting finding already exists.") from err
        return SaveFindingOutput(
            finding_id=finding.finding_id, validation_status=finding.validation_status.value
        )

    @register_tool(
        registry,
        tool_metadata(
            "save_agent_summary",
            "Save your own working summary for this incident.",
            category="memory",
            allowed_agents=reasoning,
            environments=deps.environments,
            max_results=1,
            read_only=False,
            risk_level=RiskLevel.LOW,
        ),
        SaveSummaryInput,
        SummaryOutput,
    )
    async def save_agent_summary(
        args: SaveSummaryInput, context: ToolExecutionContext
    ) -> SummaryOutput:
        try:
            with dependency_guard():
                saved = await mem.service.save_agent_summary(
                    agent_id=context.agent_id,
                    incident_id=args.incident_id,
                    text=args.text,
                    expected_version=args.expected_version,
                )
        except VersionConflictError as err:
            raise ToolExecutionError("Summary changed; re-read it and retry.") from err
        return SummaryOutput(text=saved.text, version=saved.version)
