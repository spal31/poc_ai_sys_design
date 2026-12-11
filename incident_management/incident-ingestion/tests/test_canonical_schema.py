from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from schemas import SCHEMA_VERSION, AlertSource, CanonicalIncident, IncidentStatus, Severity, make_incident_id

START = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)


def _incident(**overrides):
    fields = dict(
        incident_id="abc",
        source=AlertSource.PROMETHEUS,
        source_alert_id="fp",
        alert_name="SomeAlert",
        title="Some alert",
        severity=Severity.WARNING,
        status=IncidentStatus.FIRING,
        started_at=START,
        received_at=START,
    )
    fields.update(overrides)
    return CanonicalIncident(**fields)


def test_valid_incident_defaults():
    incident = _incident()
    assert incident.schema_version == SCHEMA_VERSION
    assert incident.labels == {}
    assert incident.ended_at is None


def test_datetimes_converted_to_utc():
    ist = timezone(timedelta(hours=5, minutes=30))
    incident = _incident(started_at=datetime(2026, 12, 8, 15, 30, tzinfo=ist))
    assert incident.started_at == START
    assert incident.started_at.tzinfo == UTC


@pytest.mark.parametrize("field", ["started_at", "ended_at", "received_at"])
def test_naive_datetime_rejected(field):
    with pytest.raises(ValidationError):
        _incident(**{field: datetime(2026, 12, 8, 11, 0)})


def test_ended_before_started_rejected():
    with pytest.raises(ValidationError, match="ended_at"):
        _incident(status=IncidentStatus.RESOLVED, ended_at=START - timedelta(seconds=1))


def test_firing_with_ended_at_rejected():
    with pytest.raises(ValidationError, match="only be set on resolved"):
        _incident(ended_at=START + timedelta(minutes=1))


@pytest.mark.parametrize(
    "value",
    [
        datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=1))),
        datetime(9999, 12, 31, 23, 30, tzinfo=timezone(timedelta(hours=-5))),
    ],
    ids=["underflow", "overflow"],
)
def test_out_of_range_utc_conversion_is_validation_error(value):
    with pytest.raises(ValidationError, match="out of range"):
        _incident(started_at=value)


def test_ended_equal_to_started_allowed():
    assert _incident(status=IncidentStatus.RESOLVED, ended_at=START).ended_at == START


def test_frozen():
    incident = _incident()
    with pytest.raises(ValidationError):
        incident.title = "changed"


def test_extra_fields_forbidden():
    with pytest.raises(ValidationError):
        _incident(unexpected="x")


@pytest.mark.parametrize("field", ["incident_id", "source_alert_id", "alert_name", "title"])
def test_required_strings_non_empty(field):
    with pytest.raises(ValidationError):
        _incident(**{field: ""})


def test_round_trips_through_json():
    incident = _incident(labels={"a": "b"}, status=IncidentStatus.RESOLVED, ended_at=START + timedelta(minutes=1))
    assert CanonicalIncident.model_validate_json(incident.model_dump_json()) == incident


def test_incident_id_is_deterministic_and_source_scoped():
    assert make_incident_id(AlertSource.PROMETHEUS, "x") == make_incident_id(AlertSource.PROMETHEUS, "x")
    assert make_incident_id(AlertSource.PROMETHEUS, "x") != make_incident_id(AlertSource.ELASTICSEARCH, "x")
    assert len(make_incident_id(AlertSource.PROMETHEUS, "x")) == 32


def test_incident_id_episode_scoped():
    base = make_incident_id(AlertSource.PROMETHEUS, "x")
    assert make_incident_id(AlertSource.PROMETHEUS, "x", "e1") != base
    assert make_incident_id(AlertSource.PROMETHEUS, "x", "e1") != make_incident_id(AlertSource.PROMETHEUS, "x", "e2")
    assert make_incident_id(AlertSource.PROMETHEUS, "x", None) == base
