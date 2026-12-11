import copy
import json
from datetime import UTC, datetime

import pytest

from adapters import PayloadValidationError, PrometheusAdapter
from schemas import AlertSource, IncidentStatus, Severity, make_incident_id
from tests.conftest import RECEIVED_AT


@pytest.fixture
def adapter(fixed_clock):
    return PrometheusAdapter(clock=fixed_clock)


# --- valid payloads ---------------------------------------------------------------------------------------


def test_firing_alert_maps_all_fields(adapter, am_firing):
    [incident] = adapter.adapt(am_firing)

    assert incident.source is AlertSource.PROMETHEUS
    assert incident.source_alert_id == "a1b2c3d4e5f60718"
    assert incident.incident_id == make_incident_id(
        AlertSource.PROMETHEUS, "a1b2c3d4e5f60718", incident.started_at.isoformat()
    )
    assert incident.alert_name == "DbConnectionPoolExhausted"
    assert incident.title == "payment-service database connection pool is exhausted"
    assert incident.description.startswith("Pool utilization is 100%")
    assert incident.severity is Severity.CRITICAL
    assert incident.status is IncidentStatus.FIRING
    assert incident.service == "payment-service"
    assert incident.team == "payments"
    assert incident.started_at == datetime(2026, 12, 8, 10, 5, 20, tzinfo=UTC)
    assert incident.ended_at is None
    assert incident.runbook_url == "incident-simulator/runbooks/db-connection-exhaustion.md"
    assert incident.labels["instance"] == "payment-service:9103"
    assert incident.generator_url.startswith("http://localhost:9090/graph")
    assert incident.received_at == RECEIVED_AT


def test_resolved_alert(adapter, am_resolved):
    [incident] = adapter.adapt(am_resolved)

    assert incident.status is IncidentStatus.RESOLVED
    assert incident.ended_at == datetime(2026, 12, 8, 10, 6, 15, tzinfo=UTC)
    assert incident.description is None


def test_firing_and_resolved_share_incident_id(adapter, am_firing, am_resolved):
    [firing] = adapter.adapt(am_firing)
    [resolved] = adapter.adapt(am_resolved)
    assert firing.incident_id == resolved.incident_id


def test_refire_gets_new_incident_id(adapter, am_firing):
    [first] = adapter.adapt(am_firing)
    am_firing["alerts"][0]["startsAt"] = "2026-12-08T10:20:00Z"
    [second] = adapter.adapt(am_firing)
    assert first.source_alert_id == second.source_alert_id
    assert first.incident_id != second.incident_id


def test_batch_yields_one_incident_per_alert(adapter, am_firing):
    second = copy.deepcopy(am_firing["alerts"][0])
    second["labels"]["alertname"] = "RedisMemoryExhausted"
    second["fingerprint"] = "ffff000011112222"
    am_firing["alerts"].append(second)

    incidents = adapter.adapt(am_firing)

    assert [i.alert_name for i in incidents] == ["DbConnectionPoolExhausted", "RedisMemoryExhausted"]
    assert len({i.incident_id for i in incidents}) == 2


@pytest.mark.parametrize("encode", [json.dumps, lambda p: json.dumps(p).encode()], ids=["str", "bytes"])
def test_accepts_json_text(adapter, am_firing, encode):
    [from_text] = adapter.adapt(encode(am_firing))
    [from_dict] = adapter.adapt(am_firing)
    assert from_text == from_dict


# --- edge cases -------------------------------------------------------------------------------------------


def test_firing_alert_ignores_provisional_ends_at(adapter, am_firing):
    am_firing["alerts"][0]["endsAt"] = "2026-12-08T10:09:20Z"
    [incident] = adapter.adapt(am_firing)
    assert incident.ended_at is None


def test_resolved_alert_with_zero_ends_at(adapter, am_resolved):
    am_resolved["alerts"][0]["endsAt"] = "0001-01-01T00:00:00Z"
    [incident] = adapter.adapt(am_resolved)
    assert incident.ended_at is None


def test_title_falls_back_to_alertname(adapter, am_firing):
    am_firing["alerts"][0]["annotations"] = {}
    [incident] = adapter.adapt(am_firing)
    assert incident.title == "DbConnectionPoolExhausted"
    assert incident.description is None
    assert incident.runbook_url is None


def test_blank_summary_falls_back_to_alertname(adapter, am_firing):
    am_firing["alerts"][0]["annotations"]["summary"] = "   "
    [incident] = adapter.adapt(am_firing)
    assert incident.title == "DbConnectionPoolExhausted"


def test_runbook_url_annotation_preferred(adapter, am_firing):
    am_firing["alerts"][0]["annotations"]["runbook_url"] = "https://runbooks.example/db"
    [incident] = adapter.adapt(am_firing)
    assert incident.runbook_url == "https://runbooks.example/db"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("critical", Severity.CRITICAL),
        ("PAGE", Severity.CRITICAL),
        ("error", Severity.HIGH),
        ("warn", Severity.WARNING),
        ("info", Severity.INFO),
        ("bogus", Severity.UNKNOWN),
        (None, Severity.UNKNOWN),
    ],
)
def test_severity_mapping(adapter, am_firing, label, expected):
    labels = am_firing["alerts"][0]["labels"]
    if label is None:
        del labels["severity"]
    else:
        labels["severity"] = label
    [incident] = adapter.adapt(am_firing)
    assert incident.severity is expected


def test_service_falls_back_to_job_then_none(adapter, am_firing):
    labels = am_firing["alerts"][0]["labels"]
    del labels["service"]
    [incident] = adapter.adapt(am_firing)
    assert incident.service == "payment-service"

    del labels["job"]
    [incident] = adapter.adapt(am_firing)
    assert incident.service is None


def test_non_utc_offsets_normalized(adapter, am_resolved):
    am_resolved["alerts"][0]["startsAt"] = "2026-12-08T15:35:20+05:30"
    am_resolved["alerts"][0]["endsAt"] = "2026-12-08T15:36:15+05:30"
    [incident] = adapter.adapt(am_resolved)
    assert incident.started_at == datetime(2026, 12, 8, 10, 5, 20, tzinfo=UTC)
    assert incident.started_at.utcoffset().total_seconds() == 0
    assert incident.ended_at.utcoffset().total_seconds() == 0


def test_unknown_fields_ignored(adapter, am_firing):
    am_firing["somethingNew"] = {"x": 1}
    am_firing["alerts"][0]["silencedBy"] = ["abc"]
    [incident] = adapter.adapt(am_firing)
    assert incident.alert_name == "DbConnectionPoolExhausted"


def test_missing_fingerprint_uses_stable_label_hash(adapter, am_firing):
    del am_firing["alerts"][0]["fingerprint"]
    [first] = adapter.adapt(am_firing)
    am_firing["alerts"][0]["labels"] = dict(reversed(list(am_firing["alerts"][0]["labels"].items())))
    [second] = adapter.adapt(am_firing)
    assert first.source_alert_id == second.source_alert_id
    assert first.incident_id == second.incident_id


def test_adapter_does_not_mutate_input(adapter, am_firing):
    before = copy.deepcopy(am_firing)
    adapter.adapt(am_firing)
    assert am_firing == before


# --- malformed payloads -----------------------------------------------------------------------------------


def _drop(path):
    def mutate(payload):
        target = payload
        for key in path[:-1]:
            target = target[key]
        del target[path[-1]]

    return mutate


def _set(path, value):
    def mutate(payload):
        target = payload
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return mutate


@pytest.mark.parametrize(
    "mutate",
    [
        _set(["alerts"], []),
        _drop(["alerts"]),
        _drop(["status"]),
        _set(["status"], "pending"),
        _drop(["alerts", 0, "labels", "alertname"]),
        _set(["alerts", 0, "labels", "alertname"], ""),
        _drop(["alerts", 0, "startsAt"]),
        _set(["alerts", 0, "startsAt"], "not-a-timestamp"),
        _set(["alerts", 0, "startsAt"], "2026-12-08T10:05:20"),
        _set(["alerts", 0, "labels", "team"], 42),
        _set(["alerts", 0], "not-an-object"),
        _set(["truncatedAlerts"], 3),
        _set(["alerts", 0, "startsAt"], "0001-01-01T00:00:00+01:00"),
        _set(["alerts", 0, "startsAt"], "9999-12-31T23:30:00-05:00"),
    ],
    ids=[
        "empty-alerts",
        "missing-alerts",
        "missing-status",
        "bad-status",
        "missing-alertname",
        "blank-alertname",
        "missing-startsAt",
        "bad-startsAt",
        "naive-startsAt",
        "non-string-label",
        "alert-not-object",
        "truncated-batch",
        "startsAt-utc-underflow",
        "startsAt-utc-overflow",
    ],
)
def test_malformed_payload_rejected(adapter, am_firing, mutate):
    mutate(am_firing)
    with pytest.raises(PayloadValidationError) as exc_info:
        adapter.adapt(am_firing)
    assert exc_info.value.source is AlertSource.PROMETHEUS
    assert exc_info.value.errors


@pytest.mark.parametrize("payload", [None, [], "[]", "null", b"{not json", "", 42], ids=repr)
def test_non_object_payload_rejected(adapter, payload):
    with pytest.raises(PayloadValidationError):
        adapter.adapt(payload)


def test_resolved_before_start_rejected(adapter, am_resolved):
    am_resolved["alerts"][0]["endsAt"] = "2026-12-08T10:00:00Z"
    with pytest.raises(PayloadValidationError, match="ended_at"):
        adapter.adapt(am_resolved)


def test_error_does_not_echo_payload(adapter, am_firing):
    secret = "s3cr3t-token-value"
    am_firing["alerts"][0]["startsAt"] = secret
    with pytest.raises(PayloadValidationError) as exc_info:
        adapter.adapt(am_firing)
    assert secret not in str(exc_info.value)
    assert secret not in repr(exc_info.value.errors)


def test_error_redacts_payload_dict_keys(adapter, am_firing):
    am_firing["alerts"][0]["labels"]["s3cr3t-key"] = 5
    am_firing["commonAnnotations"]["s3cr3t-ann"] = 5
    with pytest.raises(PayloadValidationError) as exc_info:
        adapter.adapt(am_firing)
    assert "s3cr3t" not in str(exc_info.value)
    assert "s3cr3t" not in repr(exc_info.value.errors)
    assert "alerts.0.labels.<key>" in str(exc_info.value)
