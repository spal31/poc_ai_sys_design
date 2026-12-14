from datetime import timedelta

import pytest

from adapters import get_adapter
from core.config import IngestionSettings
from schemas import Severity
from services import BusinessValidationError, ValidationService


def firing(am_firing, fixed_clock, **label_overrides):
    am_firing["alerts"][0]["labels"].update(label_overrides)
    return get_adapter("prometheus", clock=fixed_clock).adapt(am_firing)


def codes(excinfo) -> set[str]:
    return {v.code for v in excinfo.value.violations}


def test_valid_incident_passes(am_firing, fixed_clock):
    ValidationService().validate(firing(am_firing, fixed_clock))


def test_valid_kibana_incident_has_service_from_tag(kibana_active, fixed_clock):
    ValidationService().validate(get_adapter("elasticsearch", clock=fixed_clock).adapt(kibana_active))


def test_empty_batch_rejected():
    with pytest.raises(BusinessValidationError) as e:
        ValidationService().validate([])
    assert codes(e) == {"empty_payload"}


def test_missing_service(am_firing, fixed_clock):
    del am_firing["alerts"][0]["labels"]["service"], am_firing["alerts"][0]["labels"]["job"]
    with pytest.raises(BusinessValidationError) as e:
        ValidationService().validate(get_adapter("prometheus", clock=fixed_clock).adapt(am_firing))
    assert codes(e) == {"missing_service"}


def test_job_label_satisfies_service(am_firing, fixed_clock):
    del am_firing["alerts"][0]["labels"]["service"]
    ValidationService().validate(get_adapter("prometheus", clock=fixed_clock).adapt(am_firing))


@pytest.mark.parametrize("env", ["prod", "Production", "stg", "dev", "qa"])
def test_valid_environments(am_firing, fixed_clock, env):
    ValidationService().validate(firing(am_firing, fixed_clock, environment=env))


def test_invalid_environment_and_no_value_echo(am_firing, fixed_clock):
    with pytest.raises(BusinessValidationError) as e:
        ValidationService().validate(firing(am_firing, fixed_clock, env="mars-colony"))
    assert codes(e) == {"invalid_environment"}
    assert "mars-colony" not in str(e.value)


def test_missing_environment_with_invalid_default(am_firing, fixed_clock):
    svc = ValidationService(IngestionSettings(default_environment="nowhere"))
    with pytest.raises(BusinessValidationError) as e:
        svc.validate(firing(am_firing, fixed_clock))
    assert codes(e) == {"missing_environment"}


@pytest.mark.parametrize("sev", ["bogus", ""])
def test_unsupported_severity(am_firing, fixed_clock, sev):
    with pytest.raises(BusinessValidationError) as e:
        ValidationService().validate(firing(am_firing, fixed_clock, severity=sev))
    assert codes(e) == {"unsupported_severity"}


def test_missing_severity_label_is_unsupported(am_firing, fixed_clock):
    del am_firing["alerts"][0]["labels"]["severity"]
    with pytest.raises(BusinessValidationError) as e:
        ValidationService().validate(get_adapter("prometheus", clock=fixed_clock).adapt(am_firing))
    assert codes(e) == {"unsupported_severity"}


def test_future_timestamp_beyond_skew(am_firing, fixed_clock):
    am_firing["alerts"][0]["startsAt"] = "2026-12-08T10:20:00Z"  # received_at is 10:07
    with pytest.raises(BusinessValidationError) as e:
        ValidationService().validate(get_adapter("prometheus", clock=fixed_clock).adapt(am_firing))
    assert codes(e) == {"future_timestamp"}


def test_small_future_skew_is_tolerated(am_firing, fixed_clock):
    am_firing["alerts"][0]["startsAt"] = "2026-12-08T10:09:00Z"
    ValidationService().validate(get_adapter("prometheus", clock=fixed_clock).adapt(am_firing))


def test_old_firing_alert_is_not_stale(am_firing, fixed_clock):
    am_firing["alerts"][0]["startsAt"] = "2026-01-01T00:00:00Z"  # long-running, re-notified
    ValidationService().validate(get_adapter("prometheus", clock=fixed_clock).adapt(am_firing))


def test_stale_resolved_event(am_resolved, fixed_clock):
    am_resolved["alerts"][0].update(startsAt="2026-11-30T00:00:00Z", endsAt="2026-12-01T00:00:00Z")
    svc = ValidationService(IngestionSettings(max_resolved_age_seconds=3600))
    with pytest.raises(BusinessValidationError) as e:
        svc.validate(get_adapter("prometheus", clock=fixed_clock).adapt(am_resolved))
    assert codes(e) == {"stale_event"}


def test_recent_resolved_event_passes(am_resolved, fixed_clock):
    ValidationService().validate(get_adapter("prometheus", clock=fixed_clock).adapt(am_resolved))


def test_future_ended_at(am_resolved, fixed_clock):
    am_resolved["alerts"][0]["endsAt"] = "2026-12-09T00:00:00Z"
    with pytest.raises(BusinessValidationError) as e:
        ValidationService().validate(get_adapter("prometheus", clock=fixed_clock).adapt(am_resolved))
    assert "future_timestamp" in codes(e)


def test_insufficient_evidence(am_firing, fixed_clock):
    alert = am_firing["alerts"][0]
    alert["annotations"] = {}
    del alert["generatorURL"]
    am_firing["commonAnnotations"] = {}
    with pytest.raises(BusinessValidationError) as e:
        ValidationService().validate(get_adapter("prometheus", clock=fixed_clock).adapt(am_firing))
    assert codes(e) == {"insufficient_evidence"}


def test_annotation_alone_is_evidence(am_firing, fixed_clock):
    alert = am_firing["alerts"][0]
    alert["annotations"] = {"summary": "pool exhausted"}
    del alert["generatorURL"]
    ValidationService().validate(get_adapter("prometheus", clock=fixed_clock).adapt(am_firing))


def test_blank_source_event_id_rejected(am_firing, fixed_clock):
    [incident] = firing(am_firing, fixed_clock)
    blank = incident.model_copy(update={"source_alert_id": "  "})
    with pytest.raises(BusinessValidationError) as e:
        ValidationService().validate([blank])
    assert codes(e) == {"missing_source_event_id"}


def test_all_violations_reported_with_index(am_firing, fixed_clock):
    second = {**am_firing["alerts"][0], "fingerprint": "ff", "labels": {"alertname": "X", "severity": "bogus"}}
    am_firing["alerts"].append(second)
    with pytest.raises(BusinessValidationError) as e:
        ValidationService().validate(get_adapter("prometheus", clock=fixed_clock).adapt(am_firing))
    got = {(v.index, v.code) for v in e.value.violations}
    assert got == {(1, "missing_service"), (1, "unsupported_severity")}
    assert Severity.UNKNOWN  # sanity: the rule keys off the canonical enum
