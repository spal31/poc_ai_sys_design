"""The `EvaluationSink` the workflow is given at runtime (wiring point with incident-agents).

On each stage completion it builds the redacted context, writes an immutable snapshot, and adds an event to
the outbox. That is all: no evaluator and no model runs here, so the incident workflow never waits on
evaluation. Failures are swallowed by the workflow's `emit_stage`."""

import asyncio
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from bootstrap import Platform

from incident_eval.context.builder import build_context
from incident_eval.context.store import SnapshotStore
from incident_eval.events.outbox import FileEventOutbox, make_event_id
from incident_eval.schemas import EvaluationContext, StageEvent


class RuntimeEvaluationSink:
    def __init__(
        self,
        platform: Platform,
        snapshots: SnapshotStore,
        outbox: FileEventOutbox,
        *,
        expected_for: Callable[[str], Mapping[str, Any] | None] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._platform, self._snapshots, self._outbox = platform, snapshots, outbox
        self._expected_for, self._clock = expected_for, clock

    async def stage_completed(self, stage: str, state: Mapping[str, Any], *, langfuse_trace_id: str | None) -> None:
        incident_id = str(state.get("incident_id", ""))
        expected = self._expected_for(incident_id) if self._expected_for else None
        context = await build_context(self._platform, state, stage=stage,
                                      trace_id=langfuse_trace_id or "", expected=expected)
        version = await asyncio.to_thread(self._snapshots.save, context)
        event = StageEvent(
            event_id=make_event_id(context.execution_id, stage, version), incident_id=incident_id,
            execution_id=context.execution_id, trace_id=context.trace_id, stage=stage,
            context_version=version, occurred_at=self._clock(),
        )
        await asyncio.to_thread(self._outbox.add, event)


class CollectingSink:
    """Keeps contexts in memory. Used by offline experiments, which evaluate in-process."""

    def __init__(self, platform: Platform, *, expected: Mapping[str, Any] | None = None) -> None:
        self._platform, self._expected = platform, expected
        self.contexts: list[EvaluationContext] = []

    async def stage_completed(self, stage: str, state: Mapping[str, Any], *, langfuse_trace_id: str | None) -> None:
        self.contexts.append(await build_context(self._platform, state, stage=stage,
                                                 trace_id=langfuse_trace_id or "", expected=self._expected))
