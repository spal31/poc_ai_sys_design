-- Transactional outbox: rows are written with the domain change and relayed to Kafka by
-- `python -m messaging.outbox_publisher`. Lifecycle: pending -> published | failed (dead letter).
-- Statements are separated by a semicolon at the end of a line. Keep all statements idempotent.

CREATE TABLE IF NOT EXISTS outbox_events (
    id              BIGSERIAL PRIMARY KEY,
    event_id        UUID        NOT NULL UNIQUE,
    event_type      TEXT        NOT NULL CHECK (event_type <> ''),
    signal_id       TEXT        NOT NULL CHECK (signal_id <> ''),
    schema_version  INTEGER     NOT NULL,
    occurred_at     TIMESTAMPTZ NOT NULL,
    payload         JSONB       NOT NULL,
    status          TEXT        NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'published', 'failed')),
    attempts        INTEGER     NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    locked_by       TEXT,
    locked_until    TIMESTAMPTZ,
    last_error      TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at    TIMESTAMPTZ,
    failed_at       TIMESTAMPTZ,
    kafka_topic     TEXT,
    kafka_partition INTEGER,
    kafka_offset    BIGINT
);

CREATE INDEX IF NOT EXISTS outbox_events_pending_idx ON outbox_events (id) WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS outbox_events_pending_signal_idx ON outbox_events (signal_id, id) WHERE status = 'pending';
