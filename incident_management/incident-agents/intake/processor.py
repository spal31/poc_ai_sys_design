"""Runs one mapped signal through the workflow, deduplicating on the ingestion `event_id`.

Delivery from the outbox is at-least-once, so the same `event_id` can arrive again. The workflow also refuses
to start a second run for an incident id; this set only saves the work of mapping. It lives in memory, so a
restart relies on that workflow check. Approval is a human decision: a run that reaches the approval interrupt
is left pending and logged with its plan hash, never approved here.
"""

import logging
from collections import OrderedDict
from enum import StrEnum
from typing import Any, Protocol

from intake.signals import SignalMapper, SignalRejected, SignalSkipped
from tool_platform.adapters.telemetry_source import TelemetryCatalog
from workflow.state import IncidentStatus

logger = logging.getLogger(__name__)
MAX_REMEMBERED_EVENTS = 10_000


class Workflow(Protocol):
    async def run(self, incident_payload: dict[str, Any]) -> dict[str, Any]: ...


class SignalOutcome(StrEnum):
    COMPLETED = "completed"
    AWAITING_APPROVAL = "awaiting_approval"
    ESCALATED = "escalated"
    DUPLICATE = "duplicate"
    SKIPPED = "skipped"
    REJECTED = "rejected"


class SignalProcessor:
    def __init__(self, mapper: SignalMapper, telemetry: TelemetryCatalog, workflow: Workflow) -> None:
        self._mapper = mapper
        self._telemetry = telemetry
        self._workflow = workflow
        self._seen: OrderedDict[str, None] = OrderedDict()

    async def process(self, raw: bytes | str) -> SignalOutcome:
        try:
            signal = self._mapper.map(raw)
        except SignalSkipped as skipped:
            logger.info("signal skipped: %s", skipped)
            return SignalOutcome.SKIPPED
        except SignalRejected as rejected:
            logger.warning("signal rejected: %s", rejected.code)
            return SignalOutcome.REJECTED
        key = str(signal.event_id)
        if key in self._seen:
            logger.info("duplicate event %s ignored", key)
            return SignalOutcome.DUPLICATE
        self._telemetry.register(signal.incident_id, signal.telemetry_dir)
        state = await self._workflow.run(signal.payload)
        self._remember(key)  # only after the run: a crash mid-run lets the redelivery retry it
        if state.get("already_started"):
            logger.info("incident %s already has a run", signal.incident_id)
            return SignalOutcome.DUPLICATE
        if state.get("__interrupt__"):
            logger.info("incident %s awaits approval, plan_hash=%s", signal.incident_id, state.get("plan_hash"))
            return SignalOutcome.AWAITING_APPROVAL
        status = str(state.get("incident_status"))
        logger.info("incident %s finished with status %s", signal.incident_id, status)
        return SignalOutcome.ESCALATED if status == IncidentStatus.ESCALATED else SignalOutcome.COMPLETED

    def _remember(self, key: str) -> None:
        self._seen[key] = None
        while len(self._seen) > MAX_REMEMBERED_EVENTS:
            self._seen.popitem(last=False)
