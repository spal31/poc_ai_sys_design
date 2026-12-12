from datetime import UTC, datetime, timedelta, timezone

import pytest

from adapters import get_adapter
from schemas import AlertSource, Priority, Severity, SignalType
from services.normalization_service import (
    NormalizationService,
    canonical_environment,
    normalize_resource,
    normalize_signal_type,
    normalize_source,
    priority_for,
    to_utc_iso,
)


@pytest.mark.parametrize(
    ("label", "priority"),
    [("critical", Priority.P1), ("error", Priority.P2), ("high", Priority.P2), ("warning", Priority.P3),
     ("warn", Priority.P3), ("info", Priority.P4), ("CRITICAL", Priority.P1)],
)
def test_severity_label_to_priority(label, priority):
    assert priority_for(Severity.from_label(label)) is priority


def test_unknown_severity_has_no_priority():
    assert priority_for(Severity.from_label("bogus")) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("prometheus", AlertSource.PROMETHEUS), (" Alertmanager ", AlertSource.PROMETHEUS),
     ("KIBANA", AlertSource.ELASTICSEARCH), ("elastic", AlertSource.ELASTICSEARCH),
     (AlertSource.PROMETHEUS, AlertSource.PROMETHEUS), ("datadog", None), ("", None)],
)
def test_normalize_source(raw, expected):
    assert normalize_source(raw) is expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("prod", "production"), (" PRD ", "production"), ("Stage", "staging"), ("dev", "development"),
     ("qa", "test"), ("moon", None), ("", None), (None, None)],
)
def test_canonical_environment(raw, expected):
    assert canonical_environment(raw) == expected


def test_to_utc_iso_converts_offsets():
    value = datetime(2026, 12, 8, 12, 5, 20, tzinfo=timezone(timedelta(hours=2)))
    assert to_utc_iso(value) == "2026-12-08T10:05:20Z"


def test_to_utc_iso_rejects_naive():
    with pytest.raises(ValueError):
        to_utc_iso(datetime(2026, 1, 1))


def test_normalize_resource():
    assert normalize_resource("  Payment-Service:9103 ") == "payment-service:9103"
    assert normalize_resource("HTTP://Host:80/") == "host:80"
    assert normalize_resource("   ") is None
    assert normalize_resource(None) is None


def test_signal_type_alias_and_source_default():
    assert normalize_signal_type("Logs", AlertSource.PROMETHEUS) is SignalType.LOG
    assert normalize_signal_type(None, AlertSource.PROMETHEUS) is SignalType.METRIC
    assert normalize_signal_type("weird", AlertSource.ELASTICSEARCH) is SignalType.LOG


def test_normalize_prometheus_incident(am_firing, fixed_clock):
    [incident] = get_adapter("prometheus", clock=fixed_clock).adapt(am_firing)
    out = NormalizationService().normalize(incident)
    assert out.priority is Priority.P1
    assert out.resource == "payment-service:9103"
    assert out.signal_type is SignalType.METRIC
    assert out.service == "payment-service"
    assert out.started_at.tzinfo is UTC
    assert out.incident_id == incident.incident_id
    assert out.environment is None  # enrichment owns the environment


def test_normalize_kibana_incident(kibana_active, fixed_clock):
    [incident] = get_adapter("elasticsearch", clock=fixed_clock).adapt(kibana_active)
    out = NormalizationService().normalize(incident)
    assert out.priority is Priority.P2
    assert out.signal_type is SignalType.LOG
    assert out.resource is None


def test_normalize_is_idempotent_and_does_not_mutate(am_firing, fixed_clock):
    [incident] = get_adapter("prometheus", clock=fixed_clock).adapt(am_firing)
    svc = NormalizationService()
    once = svc.normalize(incident)
    assert svc.normalize(once) == once
    assert incident.priority is None


def test_label_driven_signal_type_and_trimming(am_firing, fixed_clock):
    am_firing["alerts"][0]["labels"].update({"signal_type": "Traces", "service": "  Payment-API "})
    [incident] = get_adapter("prometheus", clock=fixed_clock).adapt(am_firing)
    out = NormalizationService().normalize(incident)
    assert out.signal_type is SignalType.TRACE
    assert out.service == "payment-api"
