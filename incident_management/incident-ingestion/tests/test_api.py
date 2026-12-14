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
