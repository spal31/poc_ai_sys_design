"""Logs tool (read-only, bounded, substring match only)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from contracts import agents
from contracts.evidence import UntrustedEvidence
from contracts.ids import Identifier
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

MAX_MESSAGE_CHARS = 400
OUTPUT_BUDGET_RATIO = 0.8  # headroom for the envelope and redaction


class SearchLogsInput(ToolInput):
    incident_id: Identifier
    service: Identifier
    level: Literal["INFO", "WARN", "ERROR"] | None = None
    contains: str | None = Field(default=None, max_length=100)
    time_window_minutes: int = Field(default=30, ge=1, le=60)
    limit: int = Field(default=20, ge=1, le=50)


class LogEntry(BaseModel):
    evidence_id: str
    timestamp: datetime
    service: str
    level: str
    message: str
    details: dict[str, str | int | float | bool]


class SearchLogsOutput(ToolOutput):
    entries: list[LogEntry]
    total_matches: int
    truncated: bool


def register_logs_tools(registry: ToolRegistry, deps: ToolDeps) -> None:
    @register_tool(
        registry,
        tool_metadata(
            "search_application_logs",
            "Search recent application logs for a service by level and substring.",
            category="logs",
            allowed_agents=(agents.LOGS,),
            environments=deps.environments,
            max_results=50,
        ),
        SearchLogsInput,
        SearchLogsOutput,
    )
    async def search_application_logs(
        args: SearchLogsInput, context: ToolExecutionContext
    ) -> SearchLogsOutput:
        require_service(deps.inventory, args.service)
        records, total = await deps.logs.search(
            args.incident_id,
            service=args.service,
            level=args.level,
            contains=args.contains,
            window_minutes=args.time_window_minutes,
            limit=args.limit,
        )
        entries: list[LogEntry] = []
        evidence: list[UntrustedEvidence] = []
        # Each entry is serialised twice (entry + evidence). Stop before the gateway's output cap
        # would reject the whole call, and report the cut as `truncated` instead of an error.
        budget = int(deps.max_output_chars * OUTPUT_BUDGET_RATIO)
        used = 0
        for record in records:
            message = record.message[:MAX_MESSAGE_CHARS]
            item = evidence_for(
                prefix="LOG",
                incident_id=args.incident_id,
                source="logs",
                content=f"{record.level} {record.service}: {message}",
                timestamp=record.timestamp,
                key_parts=(record.timestamp.isoformat(), record.service, record.message),
            )
            entry = LogEntry(
                evidence_id=item.evidence_id,
                timestamp=record.timestamp,
                service=record.service,
                level=record.level,
                message=message,
                details=record.details,
            )
            used += len(entry.model_dump_json()) + len(item.model_dump_json())
            if entries and used > budget:
                break
            evidence.append(item)
            entries.append(entry)
        return SearchLogsOutput(
            entries=entries,
            total_matches=total,
            truncated=total > len(entries),
            evidence=_dedupe(evidence),
        )


def _dedupe(items: list[UntrustedEvidence]) -> list[UntrustedEvidence]:
    return list({item.evidence_id: item for item in items}.values())
