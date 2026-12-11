import copy
import json
from datetime import UTC, datetime

import pytest

from adapters import ElasticsearchAdapter, PayloadValidationError
from schemas import AlertSource, IncidentStatus, Severity, make_incident_id
from tests.conftest import RECEIVED_AT

RULE_ID = "6f1c2a40-3b1e-11ef-9a4c-0242ac120002"


@pytest.fixture
def adapter(fixed_clock):
    return ElasticsearchAdapter(clock=fixed_clock)


@pytest.fixture
def kibana_recovered(kibana_active):
    payload = copy.deepcopy(kibana_active)
    payload["status"] = "recovered"
    payload["alert"]["action_group"] = "recovered"
    payload["date"] = "2026-12-08T10:08:00Z"
    return payload


# --- valid payloads ---------------------------------------------------------------------------------------


def test_active_alert_maps_all_fields(adapter, kibana_active):
    [incident] = adapter.adapt(kibana_active)

    assert incident.source is AlertSource.ELASTICSEARCH
    assert incident.source_alert_id == f"{RULE_ID}:query matched"
    assert incident.incident_id == make_incident_id(AlertSource.ELASTICSEARCH, f"{RULE_ID}:query matched")
    assert incident.alert_name == "PaymentApi5xxSpike"
    assert incident.title == "rule 'PaymentApi5xxSpike' matched query"
    assert incident.description.startswith("Document count is 42")
    assert incident.severity is Severity.HIGH
    assert incident.status is IncidentStatus.FIRING
    assert incident.service == "payment-api"
    assert incident.team == "payments"
    assert incident.runbook_url == "incident-simulator/runbooks/db-connection-exhaustion.md"
    assert incident.started_at == datetime(2026, 12, 8, 10, 5, 30, tzinfo=UTC)
    assert incident.ended_at is None
    assert incident.labels["rule_type"] == ".es-query"
    assert incident.labels["action_group"] == "query matched"
    assert incident.annotations == {
        "message": "Document count is 42 in the last 1m in logs-payments-* index. Alert when greater than 20.",
        "value": "42",
        "conditions": "Number of matching documents is greater than 20",
    }
    assert incident.generator_url.startswith("http://localhost:5601/")
    assert incident.received_at == RECEIVED_AT


def test_recovered_alert(adapter, kibana_recovered):
    [incident] = adapter.adapt(kibana_recovered)
    assert incident.status is IncidentStatus.RESOLVED
    assert incident.ended_at == datetime(2026, 12, 8, 10, 8, tzinfo=UTC)


def test_active_and_recovered_share_incident_id(adapter, kibana_active, kibana_recovered):
    [active] = adapter.adapt(kibana_active)
    [recovered] = adapter.adapt(kibana_recovered)
    assert active.incident_id == recovered.incident_id


def test_alert_uuid_separates_episodes(adapter, kibana_active, kibana_recovered):
    kibana_active["alert"]["uuid"] = "uuid-episode-1"
    kibana_recovered["alert"]["uuid"] = "uuid-episode-1"
    [active] = adapter.adapt(kibana_active)
    [recovered] = adapter.adapt(kibana_recovered)
    assert active.incident_id == recovered.incident_id

    kibana_active["alert"]["uuid"] = "uuid-episode-2"
    [refired] = adapter.adapt(kibana_active)
    assert refired.incident_id != active.incident_id
    assert refired.source_alert_id == active.source_alert_id


@pytest.mark.parametrize("value", ["true", "false", ""])
def test_flapping_as_rendered_string(adapter, kibana_active, value):
    kibana_active["alert"]["flapping"] = value
    assert adapter.adapt(kibana_active)


@pytest.mark.parametrize(
    ("status", "action_group", "expected"),
    [
        (None, "recovered", IncidentStatus.RESOLVED),
        ("recovered", "query matched", IncidentStatus.RESOLVED),
        (None, "query matched", IncidentStatus.FIRING),
        ("active", "threshold met", IncidentStatus.FIRING),
    ],
)
def test_status_derivation(adapter, kibana_active, status, action_group, expected):
    if status is None:
        del kibana_active["status"]
    else:
        kibana_active["status"] = status
    kibana_active["alert"]["action_group"] = action_group
    [incident] = adapter.adapt(kibana_active)
    assert incident.status is expected


@pytest.mark.parametrize("encode", [json.dumps, lambda p: json.dumps(p).encode()], ids=["str", "bytes"])
def test_accepts_json_text(adapter, kibana_active, encode):
    assert adapter.adapt(encode(kibana_active)) == adapter.adapt(kibana_active)


# --- edge cases -------------------------------------------------------------------------------------------


def test_minimal_payload(adapter):
    payload = {
        "rule": {"id": "r1", "name": "MinimalRule"},
        "alert": {"id": "a1", "action_group": "query matched"},
        "date": "2026-12-08T10:00:00Z",
    }
    [incident] = adapter.adapt(payload)
    assert incident.title == "MinimalRule"
    assert incident.description is None
    assert incident.severity is Severity.UNKNOWN
    assert incident.service is None
    assert incident.team is None
    assert incident.runbook_url is None
    assert incident.annotations == {}
    assert "rule_type" not in incident.labels


@pytest.mark.parametrize("title", [None, "", "   "])
def test_title_falls_back_to_rule_name(adapter, kibana_active, title):
    kibana_active["context"]["title"] = title
    [incident] = adapter.adapt(kibana_active)
    assert incident.title == "PaymentApi5xxSpike"


def test_empty_tags(adapter, kibana_active):
    kibana_active["rule"]["tags"] = []
    [incident] = adapter.adapt(kibana_active)
    assert incident.service is None
    assert incident.severity is Severity.UNKNOWN


def test_severity_falls_back_to_action_group(adapter, kibana_active):
    kibana_active["rule"]["tags"] = []
    kibana_active["alert"]["action_group"] = "critical"
    [incident] = adapter.adapt(kibana_active)
    assert incident.severity is Severity.CRITICAL


def test_tag_parsing_splits_on_first_colon_and_skips_bad_tags(adapter, kibana_active):
    kibana_active["rule"]["tags"] = [
        "runbook:https://runbooks.example/db:pool",
        "Service: payment-api ",
        "no-colon",
        ":no-key",
        "no-value:",
    ]
    [incident] = adapter.adapt(kibana_active)
    assert incident.runbook_url == "https://runbooks.example/db:pool"
    assert incident.service == "payment-api"
    assert "no-colon" not in incident.labels
    assert "" not in incident.labels
    assert "no-value" not in incident.labels


def test_tags_as_comma_separated_string(adapter, kibana_active):
    # What the documented connector template sends: mustache joins the tag array with commas.
    kibana_active["rule"]["tags"] = "service:payment-api, team:payments,severity:critical,,payments"
    [incident] = adapter.adapt(kibana_active)
    assert incident.service == "payment-api"
    assert incident.team == "payments"
    assert incident.severity is Severity.CRITICAL


def test_reserved_labels_not_overridden_by_tags(adapter, kibana_active):
    kibana_active["rule"]["tags"].append("rule_id:spoofed")
    [incident] = adapter.adapt(kibana_active)
    assert incident.labels["rule_id"] == RULE_ID


def test_non_utc_date_normalized(adapter, kibana_active):
    kibana_active["date"] = "2026-12-08T05:05:30-05:00"
    [incident] = adapter.adapt(kibana_active)
    assert incident.started_at == datetime(2026, 12, 8, 10, 5, 30, tzinfo=UTC)
    assert incident.started_at.utcoffset().total_seconds() == 0


def test_unknown_fields_ignored(adapter, kibana_active):
    kibana_active["space_id"] = "default"
    kibana_active["context"]["hits"] = [{"_id": "x"}]
    [incident] = adapter.adapt(kibana_active)
    assert incident.alert_name == "PaymentApi5xxSpike"


# --- malformed payloads -----------------------------------------------------------------------------------


def _mutation(path, value=..., delete=False):
    def mutate(payload):
        target = payload
        for key in path[:-1]:
            target = target[key]
        if delete:
            del target[path[-1]]
        else:
            target[path[-1]] = value

    return mutate


@pytest.mark.parametrize(
    "mutate",
    [
        _mutation(["rule"], delete=True),
        _mutation(["rule", "id"], delete=True),
        _mutation(["rule", "id"], ""),
        _mutation(["rule", "name"], delete=True),
        _mutation(["alert"], delete=True),
        _mutation(["alert", "action_group"], delete=True),
        _mutation(["date"], delete=True),
        _mutation(["date"], "yesterday"),
        _mutation(["date"], "2026-12-08T10:05:30"),
        _mutation(["status"], "firing"),
        _mutation(["rule", "tags"], 42),
        _mutation(["context"], "not-an-object"),
        _mutation(["date"], "0001-01-01T00:30:00+01:00"),
    ],
    ids=[
        "missing-rule",
        "missing-rule-id",
        "blank-rule-id",
        "missing-rule-name",
        "missing-alert",
        "missing-action-group",
        "missing-date",
        "bad-date",
        "naive-date",
        "bad-status",
        "tags-not-list",
        "context-not-object",
        "date-utc-underflow",
    ],
)
def test_malformed_payload_rejected(adapter, kibana_active, mutate):
    mutate(kibana_active)
    with pytest.raises(PayloadValidationError) as exc_info:
        adapter.adapt(kibana_active)
    assert exc_info.value.source is AlertSource.ELASTICSEARCH


@pytest.mark.parametrize("payload", [None, [], "[]", b"\xff\xfe", "{", 3.14], ids=repr)
def test_non_object_payload_rejected(adapter, payload):
    with pytest.raises(PayloadValidationError):
        adapter.adapt(payload)


def test_error_does_not_echo_payload(adapter, kibana_active):
    secret = "s3cr3t-token-value"
    kibana_active["date"] = secret
    with pytest.raises(PayloadValidationError) as exc_info:
        adapter.adapt(kibana_active)
    assert secret not in str(exc_info.value)
    assert secret not in repr(exc_info.value.errors)
