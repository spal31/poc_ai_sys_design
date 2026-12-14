-- Incident read model. One row per alert episode, keyed by incident_id. `document` holds the full
-- CanonicalIncident JSON. The other columns exist for filtering and sorting.
-- Statements are separated by a semicolon at the end of a line. Keep all statements idempotent.

CREATE TABLE IF NOT EXISTS incidents (
    incident_id    TEXT        PRIMARY KEY,
    source         TEXT        NOT NULL,
    severity       TEXT        NOT NULL,
    priority       TEXT,
    status         TEXT        NOT NULL CHECK (status IN ('firing', 'resolved')),
    service        TEXT,
    team           TEXT,
    environment    TEXT,
    alert_name     TEXT        NOT NULL,
    title          TEXT        NOT NULL,
    started_at     TIMESTAMPTZ NOT NULL,
    received_at    TIMESTAMPTZ NOT NULL,
    document       JSONB       NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS incidents_started_idx ON incidents (started_at DESC, incident_id);

CREATE INDEX IF NOT EXISTS incidents_service_idx ON incidents (service, started_at DESC);

CREATE INDEX IF NOT EXISTS incidents_status_idx ON incidents (status, started_at DESC);
