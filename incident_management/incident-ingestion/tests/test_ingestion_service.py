import pytest

from adapters import PayloadValidationError, UnknownSourceError
from repositories.incident_repository import SaveOutcome
from schemas import IncidentStatus, Priority, SignalType
from services import (
    BusinessValidationError,
    EnrichmentService,
    IngestionService,
    PersistenceError,
    ServiceContext,
    make_event_id,
)
from core.config import IngestionSettings


def test_ingest_prometheus_persists_normalized_enriched_incident(ingestion, repo, am_firing):
    result = ingestion.ingest("prometheus", am_firing)
    [item] = result.incidents
    assert item.outcome is SaveOutcome.CREATED
    stored = repo.incidents[item.incident_id]
    assert stored.priority is Priority.P1
    assert stored.environment == "production"
    assert stored.signal_type is SignalType.METRIC
    assert stored.resource == "payment-service:9103"


def test_ingest_accepts_json_bytes_and_source_alias(ingestion, am_firing):
    import json

    result = ingestion.ingest("Alertmanager", json.dumps(am_firing).encode())
    assert result.source.value == "prometheus"


def test_ingest_kibana(ingestion, repo, kibana_active):
    [item] = ingestion.ingest("elasticsearch", kibana_active).incidents
    assert repo.incidents[item.incident_id].signal_type is SignalType.LOG


def test_outbox_event_written_with_incident(ingestion, repo, am_firing):
    [item] = ingestion.ingest("prometheus", am_firing).incidents
    [envelope] = repo.outbox.values()
    assert envelope.event_type == "signal.received"
    assert envelope.signal_id == item.incident_id
    assert envelope.payload["priority"] == "P1"
    assert envelope.event_id == make_event_id(repo.incidents[item.incident_id])


def test_replaying_same_notification_is_duplicate(ingestion, repo, am_firing):
    ingestion.ingest("prometheus", am_firing)
    [item] = ingestion.ingest("prometheus", am_firing).incidents
    assert item.outcome is SaveOutcome.DUPLICATE
    assert len(repo.outbox) == 1


def test_firing_then_resolved_same_incident(ingestion, repo, am_firing, am_resolved):
    [first] = ingestion.ingest("prometheus", am_firing).incidents
    [second] = ingestion.ingest("prometheus", am_resolved).incidents
    assert first.incident_id == second.incident_id
    assert second.outcome is SaveOutcome.UPDATED
    assert repo.incidents[first.incident_id].status is IncidentStatus.RESOLVED
    assert len(repo.outbox) == 2


def test_batch_saved_in_one_call(ingestion, repo, am_firing):
    am_firing["alerts"].append({**am_firing["alerts"][0], "fingerprint": "second0000000001"})
    result = ingestion.ingest("prometheus", am_firing)
    assert len(result.incidents) == 2
    assert repo.save_calls == 1


def test_unknown_source(ingestion, repo):
    with pytest.raises(UnknownSourceError):
        ingestion.ingest("datadog", {})
    assert repo.save_calls == 0


def test_malformed_payload_not_persisted(ingestion, repo):
    with pytest.raises(PayloadValidationError):
        ingestion.ingest("prometheus", b"{not json")
    assert repo.save_calls == 0


def test_business_failure_not_persisted(ingestion, repo, am_firing):
    am_firing["alerts"][0]["labels"]["severity"] = "bogus"
    with pytest.raises(BusinessValidationError):
        ingestion.ingest("prometheus", am_firing)
    assert repo.save_calls == 0


def test_one_bad_alert_rejects_whole_batch(ingestion, repo, am_firing):
    bad = {**am_firing["alerts"][0], "fingerprint": "bad", "labels": {"alertname": "X", "service": "s"}}
    am_firing["alerts"].append(bad)
    with pytest.raises(BusinessValidationError):
        ingestion.ingest("prometheus", am_firing)
    assert repo.incidents == {}


def test_storage_failure_wrapped_without_leaking_details(ingestion, repo, am_firing):
    repo.fail_with = RuntimeError("password=hunter2")
    with pytest.raises(PersistenceError) as e:
        ingestion.ingest("prometheus", am_firing)
    assert "hunter2" not in str(e.value)
    assert e.value.__cause__ is None


def test_enrichment_fills_gaps_but_never_overwrites(repo, fixed_clock, am_firing):
    am_firing["alerts"][0]["labels"]["env"] = "stg"
    del am_firing["alerts"][0]["labels"]["team"]
    catalog = {"payment-service": ServiceContext(team="fallback-team", runbook_url="rb")}
    svc = IngestionService(repo, enrichment=EnrichmentService(IngestionSettings(), catalog), clock=fixed_clock)
    [item] = svc.ingest("prometheus", am_firing).incidents
    stored = repo.incidents[item.incident_id]
    assert (stored.environment, stored.team) == ("staging", "fallback-team")
    assert stored.runbook_url == "incident-simulator/runbooks/db-connection-exhaustion.md"


def test_event_id_is_stable_and_status_specific(ingestion, repo, am_firing, am_resolved):
    ingestion.ingest("prometheus", am_firing)
    ingestion.ingest("prometheus", am_resolved)
    assert len(set(repo.outbox)) == 2
