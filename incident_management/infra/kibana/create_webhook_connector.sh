#!/usr/bin/env bash
# Creates the Kibana webhook connector that posts rule alerts to incident-ingestion.
# Idempotent: uses a fixed connector id, so re-running just reports the existing one.
#   docker compose up -d kibana && bash infra/kibana/create_webhook_connector.sh
# Then, per rule, add an action using this connector for BOTH "Active" and "Recovered"
# groups, with the body from infra/kibana/webhook_body.json. Tag each rule with
# service:<x>, severity:<x> (and optionally team:<x>, runbook:<x>).
set -euo pipefail

KIBANA_URL="${KIBANA_URL:-http://localhost:5601}"
INGEST_URL="${INGEST_URL:-http://host.docker.internal:8000/api/v1/ingestion/webhooks/elasticsearch}"
CONNECTOR_ID="5d2f0c1e-7b1a-4c53-9a1e-1c0d5e7b9a42"   # must be a UUID (encrypted saved object)

curl -sS -X POST "$KIBANA_URL/api/actions/connector/$CONNECTOR_ID" \
  -H 'kbn-xsrf: true' -H 'Content-Type: application/json' \
  -d "{
    \"name\": \"incident-ingestion\",
    \"connector_type_id\": \".webhook\",
    \"config\": {
      \"url\": \"$INGEST_URL\",
      \"method\": \"post\",
      \"hasAuth\": false,
      \"headers\": {\"Content-Type\": \"application/json\"}
    }
  }"
echo
