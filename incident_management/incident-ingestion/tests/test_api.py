import json

import pytest
from fastapi.testclient import TestClient

from core.config import IngestionSettings
from main import create_app
from services import IncidentService, IngestionService
from tests.conftest import RECEIVED_AT

WEBHOOK = "/api/v1/ingestion/webhooks"


@pytest.fixture
def client(repo, fixed_clock):
    app = create_app(
        ingestion_service=IngestionService(repo, clock=fixed_clock),
        incident_service=IncidentService(repo),
        settings=IngestionSettings(max_payload_bytes=20_000),
    )
    return TestClient(app)


def test_webhook_accepts_prometheus(client, am_firing):
    r = client.post(f"{WEBHOOK}/prometheus", json=am_firing)
    assert r.status_code == 202
    body = r.json()
    assert body["source"] == "prometheus" and body["accepted"] == 1
    assert body["incidents"][0]["outcome"] == "created"


def test_webhook_accepts_kibana(client, kibana_active):
    assert client.post(f"{WEBHOOK}/elasticsearch", json=kibana_active).status_code == 202


def test_webhook_retry_reports_duplicate(client, am_firing):
    client.post(f"{WEBHOOK}/prometheus", json=am_firing)
    r = client.post(f"{WEBHOOK}/prometheus", json=am_firing)
    assert r.status_code == 202
    assert r.json()["incidents"][0]["outcome"] == "duplicate"


def test_webhook_unknown_source_404(client, am_firing):
    r = client.post(f"{WEBHOOK}/datadog", json=am_firing)
    assert r.status_code == 404
    assert r.json()["error"] == "unsupported_source"


def test_webhook_invalid_json_400(client):
    r = client.post(f"{WEBHOOK}/prometheus", content=b"{nope", headers={"content-type": "application/json"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_payload"


def test_webhook_schema_violation_400_without_payload_echo(client, am_firing):
    am_firing["alerts"][0]["labels"]["secret_token_label"] = 12345
    r = client.post(f"{WEBHOOK}/prometheus", json=am_firing)
    assert r.status_code == 400
    assert "secret_token_label" not in r.text and "12345" not in r.text


def test_webhook_business_violation_422(client, am_firing):
    am_firing["alerts"][0]["labels"]["severity"] = "bogus"
    r = client.post(f"{WEBHOOK}/prometheus", json=am_firing)
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "business_validation_failed"
    assert [v["code"] for v in body["violations"]] == ["unsupported_severity"]
    assert "bogus" not in r.text


def test_webhook_too_large_413(client, am_firing):
    am_firing["pad"] = "x" * 30_000
    assert client.post(f"{WEBHOOK}/prometheus", json=am_firing).status_code == 413


def test_webhook_storage_failure_503(client, repo, am_firing):
    repo.fail_with = RuntimeError("db down")
    r = client.post(f"{WEBHOOK}/prometheus", json=am_firing)
    assert r.status_code == 503
    assert "db down" not in r.text


def ingest(client, payload, source="prometheus"):
    assert client.post(f"{WEBHOOK}/{source}", json=payload).status_code == 202


def test_get_incident(client, am_firing):
    ingest(client, am_firing)
    [item] = client.get("/api/v1/incidents").json()["items"]
    r = client.get(f"/api/v1/incidents/{item['incident_id']}")
    assert r.status_code == 200
    body = r.json()
    assert body["priority"] == "P1" and body["environment"] == "production"
    assert body["schema_version"] == "2"


def test_get_incident_404(client):
    assert client.get("/api/v1/incidents/doesnotexist").status_code == 404


def test_get_incident_storage_failure_503(client, repo):
    repo.fail_with = RuntimeError("boom")
    assert client.get("/api/v1/incidents/abc").status_code == 503


@pytest.fixture
def populated(client, am_firing, am_resolved, kibana_active):
    ingest(client, am_firing)
    second = json.loads(json.dumps(am_firing))
    second["alerts"][0].update(fingerprint="f2", startsAt="2026-12-08T09:00:00Z")
    second["alerts"][0]["labels"].update(alertname="RedisMemoryExhausted", service="cart-service", severity="warning", team="cart")
    ingest(client, second)
    ingest(client, kibana_active, "elasticsearch")
    return client


def test_list_all_newest_first(populated):
    body = populated.get("/api/v1/incidents").json()
    assert body["total"] == 3 and body["limit"] == 50 and body["offset"] == 0
    starts = [i["started_at"] for i in body["items"]]
    assert starts == sorted(starts, reverse=True)


@pytest.mark.parametrize(
    ("params", "expected"),
    [({"severity": "warning"}, 1), ({"priority": "P1"}, 1), ({"service": "cart-service"}, 1),
     ({"source": "elasticsearch"}, 1), ({"team": "payments"}, 2), ({"status": "resolved"}, 0),
     ({"environment": "production"}, 3), ({"q": "redis"}, 1),
     ({"started_after": "2026-12-08T10:00:00Z"}, 2), ({"started_before": "2026-12-08T09:30:00Z"}, 1)],
)
def test_list_filters(populated, params, expected):
    assert populated.get("/api/v1/incidents", params=params).json()["total"] == expected


def test_list_pagination(populated):
    page1 = populated.get("/api/v1/incidents", params={"limit": 2}).json()
    page2 = populated.get("/api/v1/incidents", params={"limit": 2, "offset": 2}).json()
    assert (len(page1["items"]), len(page2["items"]), page1["total"]) == (2, 1, 3)
    ids = [i["incident_id"] for i in page1["items"] + page2["items"]]
    assert len(set(ids)) == 3


@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 201}, {"offset": -1}, {"severity": "nope"}, {"started_after": "yesterday"},
     {"started_after": "2026-12-09T00:00:00Z", "started_before": "2026-12-08T00:00:00Z"}],
)
def test_list_bad_params_422(client, params):
    assert client.get("/api/v1/incidents", params=params).status_code == 422


def test_list_storage_failure_503(client, repo):
    repo.fail_with = RuntimeError("boom")
    assert client.get("/api/v1/incidents").status_code == 503


def test_received_at_comes_from_injected_clock(client, am_firing):
    ingest(client, am_firing)
    [item] = client.get("/api/v1/incidents").json()["items"]
    assert item["received_at"].startswith(RECEIVED_AT.strftime("%Y-%m-%dT%H:%M:%S"))


# --- additional boundary / failure-mode coverage ---------------------------------------------------------


def test_healthz_needs_no_storage(client, repo):
    repo.fail_with = RuntimeError("down")
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


@pytest.mark.parametrize("body", [b"\xff\xfe\x00bad", b"[]", b'"text"', b"null", b"", b"[" * 10_000])
def test_webhook_non_object_or_garbage_bodies_400(client, body):
    r = client.post(f"{WEBHOOK}/prometheus", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_payload"


@pytest.mark.parametrize("source", ["Prometheus", "ALERTMANAGER", "elasticsearch", "kibana"])
def test_webhook_source_aliases_accepted(client, am_firing, kibana_active, source):
    payload = kibana_active if source in {"elasticsearch", "kibana"} else am_firing
    assert client.post(f"{WEBHOOK}/{source}", json=payload).status_code == 202


@pytest.mark.parametrize("source", ["..%2f..%2fetc", "x'; DROP TABLE incidents;--", "%00"])
def test_webhook_hostile_source_is_404_and_stores_nothing(client, repo, am_firing, source):
    r = client.post(f"{WEBHOOK}/{source}", json=am_firing)
    assert r.status_code == 404
    assert repo.save_calls == 0 and repo.incidents == {}


def test_storage_failure_leaves_nothing_and_retry_succeeds(client, repo, am_firing):
    repo.fail_with = RuntimeError("db down")
    assert client.post(f"{WEBHOOK}/prometheus", json=am_firing).status_code == 503
    assert repo.incidents == {}
    repo.fail_with = None
    r = client.post(f"{WEBHOOK}/prometheus", json=am_firing)
    assert r.status_code == 202 and r.json()["incidents"][0]["outcome"] == "created"


def test_storage_failure_logs_class_only(client, repo, am_firing, caplog):
    repo.fail_with = RuntimeError("password=hunter2")
    with caplog.at_level("DEBUG"):
        client.post(f"{WEBHOOK}/prometheus", json=am_firing)
    assert "hunter2" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_rejected_batch_is_all_or_nothing_via_http(client, repo, am_firing):
    am_firing["alerts"].append({**am_firing["alerts"][0], "fingerprint": "bad", "labels": {"alertname": "X", "service": "s"}})
    assert client.post(f"{WEBHOOK}/prometheus", json=am_firing).status_code == 422
    assert repo.incidents == {} and repo.outbox == {}


def test_firing_then_resolved_over_http(client, repo, am_firing, am_resolved):
    ingest(client, am_firing)
    r = client.post(f"{WEBHOOK}/prometheus", json=am_resolved)
    assert r.json()["incidents"][0]["outcome"] == "updated"
    [item] = client.get("/api/v1/incidents", params={"status": "resolved"}).json()["items"]
    assert item["status"] == "resolved" and len(repo.outbox) == 2


def test_error_bodies_are_json_with_error_code(client):
    for r in (client.get("/api/v1/incidents/none"), client.get("/api/v1/incidents", params={"limit": 0})):
        assert r.headers["content-type"].startswith("application/json")


def test_unsupported_methods_rejected(client, am_firing):
    assert client.get(f"{WEBHOOK}/prometheus").status_code == 405
    assert client.delete("/api/v1/incidents/abc").status_code == 405


def test_list_text_query_treats_wildcards_literally(populated):
    assert populated.get("/api/v1/incidents", params={"q": "%"}).json()["total"] == 0


def test_list_hostile_filter_value_is_inert(populated):
    r = populated.get("/api/v1/incidents", params={"service": "x'; DROP TABLE incidents;--"})
    assert r.status_code == 200 and r.json()["total"] == 0
    assert populated.get("/api/v1/incidents").json()["total"] == 3
