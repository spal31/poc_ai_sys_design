from datetime import UTC, datetime, timedelta

import pytest

from bootstrap import Platform
from contracts import agents
from contracts.findings import ValidationStatus
from contracts.rca import RcaReport, RejectedHypothesis
from memory import (
    ConsolidationRefusedError,
    FindingRejectedError,
    InMemoryActiveMemory,
    RemediationRecord,
    VersionConflictError,
)
from tests.conftest import INCIDENT_ID, FakeClock, call, run


def active(clock: FakeClock) -> InMemoryActiveMemory:
    return InMemoryActiveMemory(clock=clock, incident_ttl=timedelta(days=7), scratchpad_ttl=timedelta(hours=1))


def seed_evidence(platform: Platform) -> str:
    result = call(platform, agents.METRICS, "get_db_pool_metrics", {"service": "payment-service", "time_window_minutes": 30})
    return result["evidence_ids"][0]


def save(platform: Platform, evidence_id: str, **overrides: object) -> dict:
    args = {"category": "metrics", "observation": "DB pool at 100%", "evidence_refs": [evidence_id], "confidence": 0.9}
    args.update(overrides)
    return call(platform, agents.METRICS, "save_agent_finding", args)


def test_finding_saved_validated_with_trusted_agent_identity(opened: Platform) -> None:
    result = save(opened, seed_evidence(opened))
    assert result["status"] == "ok" and result["data"]["validation_status"] == "validated"
    stored = run(opened.active.list_findings(INCIDENT_ID))
    assert stored[0].agent_id == agents.METRICS and stored[0].validation_status is ValidationStatus.VALIDATED


def test_finding_with_fabricated_evidence_rejected_not_stored(opened: Platform) -> None:
    result = save(opened, "MET-FABRICATED")
    assert result["error_code"] == "invalid_arguments"
    assert run(opened.active.list_findings(INCIDENT_ID)) == []


def test_finding_without_evidence_rejected(opened: Platform) -> None:
    assert save(opened, "X", evidence_refs=[])["error_code"] == "invalid_arguments"


def test_finding_save_is_idempotent(opened: Platform) -> None:
    evidence_id = seed_evidence(opened)
    first, second = save(opened, evidence_id), save(opened, evidence_id)
    assert first["data"]["finding_id"] == second["data"]["finding_id"]
    assert len(run(opened.active.list_findings(INCIDENT_ID))) == 1


def test_repeated_save_at_a_later_time_returns_the_stored_finding(opened: Platform, clock: FakeClock) -> None:
    evidence_id = seed_evidence(opened)
    first = save(opened, evidence_id)
    clock.advance(seconds=5)
    again = run(opened.memory_service.save_finding(
        agent_id=agents.METRICS, incident_id=INCIDENT_ID, service="payment-api", category="metrics",
        observation="DB pool at 100%", evidence_refs=[evidence_id], confidence=0.9, contradicts=[]))
    assert again.finding_id == first["data"]["finding_id"]
    stored = run(opened.active.list_findings(INCIDENT_ID))
    assert len(stored) == 1 and stored[0].created_at == again.created_at
    events = [e for e in run(opened.active.list_events(INCIDENT_ID, 100)) if e.event_type == "finding_saved"]
    assert len(events) == 1  # a duplicate save does not log a second event


def test_same_finding_id_with_different_content_still_conflicts(opened: Platform, clock: FakeClock) -> None:
    evidence_id = seed_evidence(opened)
    save(opened, evidence_id)
    clock.advance(seconds=5)
    with pytest.raises(VersionConflictError):
        run(opened.memory_service.save_finding(
            agent_id=agents.METRICS, incident_id=INCIDENT_ID, service="payment-api", category="metrics",
            observation="DB pool at 100%", evidence_refs=[evidence_id], confidence=0.4, contradicts=[]))


def test_finding_secrets_redacted(opened: Platform) -> None:
    save(opened, seed_evidence(opened), observation="connection used password=hunter2")
    assert "hunter2" not in run(opened.active.list_findings(INCIDENT_ID))[0].observation


def test_finding_for_unknown_incident_rejected(platform: Platform) -> None:
    with pytest.raises(FindingRejectedError):
        run(platform.memory_service.save_finding(
            agent_id="metrics_investigator", incident_id="INC-NOPE", service="payment-api",
            category="metrics", observation="x", evidence_refs=["A"], confidence=0.5, contradicts=[]))


def test_agent_summary_optimistic_concurrency(opened: Platform) -> None:
    args = {"text": "first", "expected_version": 0}
    assert call(opened, agents.METRICS, "save_agent_summary", args)["data"]["version"] == 1
    stale = call(opened, agents.METRICS, "save_agent_summary", {"text": "other", "expected_version": 0})
    assert stale["status"] == "error"
    assert call(opened, agents.METRICS, "save_agent_summary", {"text": "second", "expected_version": 1})["data"]["version"] == 2


def test_agent_summaries_are_per_agent(opened: Platform) -> None:
    call(opened, agents.METRICS, "save_agent_summary", {"text": "metrics view", "expected_version": 0})
    other = call(opened, agents.LOGS, "get_agent_summary", {})
    assert other["data"]["text"] is None


def test_summary_version_conflict_direct(clock: FakeClock) -> None:
    store = active(clock)
    run(store.set_summary("INC-1", "a", 0))
    with pytest.raises(VersionConflictError):
        run(store.set_summary("INC-1", "b", 0))


def test_ttl_expires_active_data_and_unavailable_is_not_empty(clock: FakeClock, incident) -> None:
    store = active(clock)
    run(store.put_metadata(incident))
    run(store.append_event(INCIDENT_ID, "x", {}))
    clock.advance(days=8)
    assert run(store.get_metadata(INCIDENT_ID)) is None
    assert run(store.list_events(INCIDENT_ID, 10)) == []


def test_scratchpad_ttl_is_shorter_and_refreshed(clock: FakeClock) -> None:
    store = active(clock)
    run(store.set_agent_summary("a", "INC-1", "t", 0))
    clock.advance(minutes=50)
    run(store.set_agent_summary("a", "INC-1", "t2", 1))  # refresh
    clock.advance(minutes=50)
    assert run(store.get_agent_summary("a", "INC-1")) is not None
    clock.advance(minutes=20)
    assert run(store.get_agent_summary("a", "INC-1")) is None


def test_event_stream_is_bounded(clock: FakeClock) -> None:
    store = active(clock)
    for i in range(1100):
        run(store.append_event("INC-1", "e", {"i": i}))
    events = run(store.list_events("INC-1", 5000))
    assert len(events) == 1000 and events[-1].sequence == 1100


# -- RCA validation, consolidation, durable store ------------------------------------------------
def build_rca(platform: Platform, evidence_id: str, finding_id: str, **overrides: object) -> RcaReport:
    base = dict(
        rca_id="RCA-1001", incident_id=INCIDENT_ID, service="payment-api",
        root_cause="Database connection pool exhaustion in payment-service caused request latency.",
        supporting_finding_ids=[finding_id], supporting_evidence=[evidence_id], confidence=0.85,
        rejected_hypotheses=[RejectedHypothesis(hypothesis="bad deploy", reason="no deployments", evidence_refs=[])],
        created_at=datetime(2026, 12, 8, 11, 0, tzinfo=UTC),
    )
    base.update(overrides)
    return RcaReport.model_validate(base)


def validated_state(platform: Platform) -> tuple[str, str]:
    evidence_id = seed_evidence(platform)
    finding_id = save(platform, evidence_id)["data"]["finding_id"]
    return evidence_id, finding_id


def remediation_record() -> RemediationRecord:
    return RemediationRecord(
        remediation_id="REM-1", incident_id=INCIDENT_ID, service="payment-api", action_type="update_config",
        parameters={"pool_max_connections": 20}, risk_level="high", approval_status="approved",
        execution_status="executed", outcome="success", rollback_details="restore 10",
        created_at=datetime(2026, 12, 8, 11, 0, tzinfo=UTC),
    )


def test_rca_validation_stores_only_valid(opened: Platform) -> None:
    evidence_id, finding_id = validated_state(opened)
    bad, report = run(opened.memory_service.validate_and_store_rca(
        build_rca(opened, "MET-FAKE", finding_id), required_categories={"metrics"}))
    assert bad.validation_status is ValidationStatus.REJECTED and not report.valid
    assert run(opened.active.get_rca(INCIDENT_ID)) is None
    good, report = run(opened.memory_service.validate_and_store_rca(
        build_rca(opened, evidence_id, finding_id), required_categories={"metrics"}))
    assert good.validation_status is ValidationStatus.VALIDATED and report.valid
    assert run(opened.active.get_rca(INCIDENT_ID)) == good


def test_rca_missing_required_investigator_category(opened: Platform) -> None:
    evidence_id, finding_id = validated_state(opened)
    _, report = run(opened.memory_service.validate_and_store_rca(
        build_rca(opened, evidence_id, finding_id), required_categories={"metrics", "logs"}))
    assert "missing_category:logs" in report.issues


def stored_rca(platform: Platform) -> None:
    evidence_id, finding_id = validated_state(platform)
    run(platform.memory_service.validate_and_store_rca(build_rca(platform, evidence_id, finding_id), required_categories={"metrics"}))


def test_consolidation_requires_verification_and_validated_rca(opened: Platform) -> None:
    with pytest.raises(ConsolidationRefusedError):
        run(opened.consolidation.consolidate(INCIDENT_ID, independently_verified=False, remediation=None))
    with pytest.raises(ConsolidationRefusedError, match="validated RCA"):
        run(opened.consolidation.consolidate(INCIDENT_ID, independently_verified=True, remediation=None))


def test_consolidation_is_idempotent_and_survives_redis_expiry(opened: Platform, clock: FakeClock) -> None:
    stored_rca(opened)
    for _ in range(2):
        run(opened.consolidation.consolidate(INCIDENT_ID, independently_verified=True, remediation=remediation_record()))
    assert len(opened.durable._knowledge) == 1 and len(opened.durable._findings) == 1  # type: ignore[attr-defined]
    clock.advance(days=30)
    assert run(opened.active.get_metadata(INCIDENT_ID)) is None  # Redis data expired
    assert run(opened.durable.get_incident(INCIDENT_ID)) is not None  # durable record remains


def test_consolidation_rejects_foreign_remediation(opened: Platform) -> None:
    stored_rca(opened)
    foreign = remediation_record().model_copy(update={"incident_id": "INC-OTHER"})
    with pytest.raises(ConsolidationRefusedError):
        run(opened.consolidation.consolidate(INCIDENT_ID, independently_verified=True, remediation=foreign))


def test_durable_search_returns_validated_same_service_only(opened: Platform) -> None:
    stored_rca(opened)
    run(opened.consolidation.consolidate(INCIDENT_ID, independently_verified=True, remediation=None))
    hits = run(opened.durable.search_knowledge(service="payment-api", category=None, query="pool exhaustion", limit=5, exclude_incident_id="INC-NEW"))
    assert len(hits) == 1
    assert run(opened.durable.search_knowledge(service="redis", category=None, query="pool", limit=5, exclude_incident_id="INC-NEW")) == []
    assert run(opened.durable.search_knowledge(service="payment-api", category=None, query="pool", limit=5, exclude_incident_id=INCIDENT_ID)) == []
