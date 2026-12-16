"""Shared fixtures. Telemetry comes from simulator sample output, never ground_truth.json."""

import asyncio
import itertools
import sys
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bootstrap import Platform, build_platform  # noqa: E402
from config import PlatformSettings  # noqa: E402
from contracts import agents  # noqa: E402
from contracts.incident import IncidentMetadata  # noqa: E402
from guardrails import InMemoryApprovalService  # noqa: E402
from tool_platform import ToolExecutionContext  # noqa: E402
from tool_platform.adapters.infrastructure_adapter import Deployment  # noqa: E402

T = TypeVar("T")
SIMULATOR = Path(__file__).resolve().parents[2] / "incident-simulator"
INCIDENT_ID = "INC-1001"
OTHER_INCIDENT_ID = "INC-2002"


def run(coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 8, 11, 5, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def incident_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "incident_id": INCIDENT_ID,
        "service": "payment-api",
        "severity": "P1",
        "environment": "simulator",
        "started_at": "2026-12-08T10:30:00Z",
        "window_start": "2026-12-08T10:00:00Z",
        "window_end": "2026-12-08T11:00:00Z",
        "summary": "payment-api latency above SLO",
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def incident() -> IncidentMetadata:
    return IncidentMetadata.model_validate(incident_payload())


@pytest.fixture
def approvals(clock: FakeClock) -> InMemoryApprovalService:
    """Owned by the human-in-the-loop layer; deliberately not reachable from `Platform`."""
    return InMemoryApprovalService(clock=clock, ttl=timedelta(minutes=30))


@pytest.fixture
def platform(clock: FakeClock, approvals: InMemoryApprovalService) -> Platform:
    ticks = itertools.count()
    return build_platform(
        PlatformSettings(simulator_root=SIMULATOR),
        scenario_dirs={INCIDENT_ID: SIMULATOR / "sample-output" / "db-pool-exhaustion"},
        clock=clock,
        monotonic=lambda: float(next(ticks)),
        deployments={"payment-service": []},
        initial_remediation_state={"payment-service": {"pool_max_connections": 10}},
        approvals=approvals,
    )


@pytest.fixture
def opened(platform: Platform, incident: IncidentMetadata) -> Platform:
    run(platform.active.put_metadata(incident))
    return platform


def make_context(
    agent_id: str, *, incident_id: str = INCIDENT_ID, approval_id: str | None = None, execution: str = "exec-1"
) -> ToolExecutionContext:
    return ToolExecutionContext(
        agent_id=agent_id,
        incident_id=incident_id,
        environment="simulator",
        execution_id=execution,
        correlation_id="corr-1",
        approval_id=approval_id,
    )


def call(
    platform: Platform, agent_id: str, tool_id: str, arguments: dict[str, Any], **ctx: Any
) -> dict[str, Any]:
    result = run(platform.gateway.execute(tool_id, arguments, make_context(agent_id, **ctx)))
    return result.model_dump(mode="json")


def ready_for_remediation(platform: Platform) -> str:
    """Create evidence, a validated finding and a validated RCA. Returns an evidence id."""
    from contracts.rca import RcaReport

    pool = call(platform, agents.METRICS, "get_db_pool_metrics", {"service": "payment-service", "time_window_minutes": 30})
    evidence_id = pool["evidence_ids"][0]
    finding = call(platform, agents.METRICS, "save_agent_finding", {
        "category": "metrics", "observation": "DB pool at 100%", "evidence_refs": [evidence_id], "confidence": 0.9})
    rca = RcaReport(
        rca_id="RCA-1001", incident_id=INCIDENT_ID, service="payment-api", root_cause="DB connection pool exhaustion",
        supporting_finding_ids=[finding["data"]["finding_id"]], supporting_evidence=[evidence_id], confidence=0.8,
        created_at=datetime(2026, 12, 8, 11, 0, tzinfo=UTC))
    _, report = run(platform.memory_service.validate_and_store_rca(rca, required_categories={"metrics"}))
    assert report.valid
    return evidence_id


__all__ = ["Callable", "Deployment", "agents", "call", "make_context", "run"]
