"""Kafka signal intake: envelope mapping, dedupe, workflow hand-off and the consume loop."""

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from bootstrap import Platform
from guardrails import InMemoryApprovalService
from intake import SignalMapper, SignalOutcome, SignalProcessor
from intake.kafka_source import consume
from tests.conftest import INCIDENT_ID, SIMULATOR, FakeClock, run
from tests.fakes import ScriptedModel, happy_handlers
from workflow import IncidentWorkflow, WorkflowDeps

INGESTED_ID = "INC-7001"


def envelope(*, event_id: uuid.UUID | None = None, **incident_overrides: Any) -> bytes:
    incident = {
        "incident_id": INGESTED_ID, "source": "prometheus", "alert_name": "DbConnectionPoolExhausted",
        "title": "payment-service database connection pool is exhausted", "severity": "critical",
        "priority": "P1", "status": "firing", "service": "payment-service",
        "started_at": "2026-12-08T10:30:00Z", "received_at": "2026-12-08T10:31:00Z",
    }
    incident.update(incident_overrides)
    return json.dumps({
        "schema_version": 1, "event_id": str(event_id or uuid.uuid4()), "event_type": "signal.received",
        "signal_id": incident["incident_id"], "occurred_at": "2026-12-08T10:31:00Z", "payload": incident,
    }).encode()


@pytest.fixture
def mapper(platform: Platform) -> SignalMapper:
    return SignalMapper(platform.inventory, simulator_root=SIMULATOR, environment="simulator")


class RecordingWorkflow:
    def __init__(self, result: dict[str, Any] | None = None) -> None:
        self.payloads: list[dict[str, Any]] = []
        self.result = result or {"incident_status": "RECOVERED"}

    async def run(self, incident_payload: dict[str, Any]) -> dict[str, Any]:
        self.payloads.append(incident_payload)
        return self.result


def test_firing_signal_maps_to_a_valid_workflow_payload(mapper: SignalMapper) -> None:
    signal = mapper.map(envelope())
    assert signal.payload == {
        "incident_id": INGESTED_ID, "service": "payment-service", "severity": "P1", "environment": "simulator",
        "started_at": "2026-12-08T10:30:00Z", "window_start": "2026-12-08T10:00:00Z",
        "window_end": "2026-12-08T11:00:00Z", "summary": "payment-service database connection pool is exhausted",
    }
    assert signal.telemetry_dir.name == "db-pool-exhaustion"


def test_unknown_service_falls_back_to_the_scenario_service_and_priority_to_severity(mapper: SignalMapper) -> None:
    payload = mapper.map(envelope(service="host-42", priority=None, severity="high")).payload
    assert payload["service"] == "payment-service" and payload["severity"] == "P2"


@pytest.mark.parametrize(
    ("raw", "outcome"),
    [
        (envelope(status="resolved"), SignalOutcome.SKIPPED),
        (envelope(alert_name="SomethingElse"), SignalOutcome.REJECTED),
        (b"not json", SignalOutcome.REJECTED),
        (b'{"schema_version": 2, "event_id": "x"}', SignalOutcome.REJECTED),
        (envelope().replace(b"signal.received", b"other.event"), SignalOutcome.SKIPPED),
    ],
)
def test_signals_that_need_no_run_never_reach_the_workflow(mapper: SignalMapper, platform: Platform,
                                                           raw: bytes, outcome: SignalOutcome) -> None:
    workflow = RecordingWorkflow()
    assert run(SignalProcessor(mapper, platform.telemetry, workflow).process(raw)) is outcome
    assert workflow.payloads == []


def test_redelivered_event_id_runs_once(mapper: SignalMapper, platform: Platform) -> None:
    workflow = RecordingWorkflow()
    processor = SignalProcessor(mapper, platform.telemetry, workflow)
    raw = envelope()
    assert run(processor.process(raw)) is SignalOutcome.COMPLETED
    assert run(processor.process(raw)) is SignalOutcome.DUPLICATE
    assert len(workflow.payloads) == 1


def test_workflow_escalation_is_reported(mapper: SignalMapper, platform: Platform) -> None:
    escalated = SignalProcessor(mapper, platform.telemetry, RecordingWorkflow({"incident_status": "ESCALATED"}))
    assert run(escalated.process(envelope())) is SignalOutcome.ESCALATED


def test_pending_approval_and_existing_run_are_reported(mapper: SignalMapper, platform: Platform) -> None:
    pending = SignalProcessor(mapper, platform.telemetry, RecordingWorkflow({"__interrupt__": [1], "plan_hash": "h"}))
    assert run(pending.process(envelope())) is SignalOutcome.AWAITING_APPROVAL
    again = SignalProcessor(mapper, platform.telemetry, RecordingWorkflow({"already_started": True}))
    assert run(again.process(envelope())) is SignalOutcome.DUPLICATE


def test_ingested_incident_runs_the_real_workflow_to_the_approval_gate(
    platform: Platform, approvals: InMemoryApprovalService, clock: FakeClock, mapper: SignalMapper
) -> None:
    workflow = IncidentWorkflow(WorkflowDeps(platform, ScriptedModel(happy_handlers(platform)), approvals, clock))
    processor = SignalProcessor(mapper, platform.telemetry, workflow)
    # The scripted model answers for INC-1001, so the ingested incident uses that id.
    assert run(processor.process(envelope(incident_id=INCIDENT_ID))) is SignalOutcome.AWAITING_APPROVAL
    # Nothing was applied: approval is a human decision, never taken by the consumer.
    assert platform.remediation.state("payment-service")["pool_max_connections"] == 10


class FakeConsumer:
    def __init__(self, messages: list[bytes]) -> None:
        self.messages, self.commits, self.closed = list(messages), 0, False

    def poll(self, timeout_ms: int, max_records: int) -> dict[str, list[Any]]:
        if not self.messages:
            return {}
        return {"tp": [SimpleNamespace(value=self.messages.pop(0), topic="t", partition=0, offset=0)]}

    def commit(self) -> None:
        self.commits += 1

    def close(self) -> None:
        self.closed = True


def test_consume_commits_each_message_even_when_handling_fails(mapper: SignalMapper, platform: Platform) -> None:
    class Boom(RecordingWorkflow):
        async def run(self, incident_payload: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("boom")

    consumer = FakeConsumer([envelope(), b"garbage"])
    processor = SignalProcessor(mapper, platform.telemetry, Boom())
    run(consume(consumer, processor, should_stop=lambda: not consumer.messages and consumer.commits >= 2,
                poll_timeout_ms=1))
    assert consumer.commits == 2 and consumer.closed
