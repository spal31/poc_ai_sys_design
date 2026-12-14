"""Service configuration, read from env vars with local-development defaults.

Every setting has a default that works against ``../docker-compose.yml``. Secrets
(``POSTGRES_PASSWORD``) belong in ``.env``, which is gitignored. Each settings
class validates itself on construction, so a bad env var fails at startup and
not on the first message.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field


def _str(env: Mapping[str, str], name: str, default: str) -> str:
    value = env.get(name, "").strip()
    return value or default


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number") from None


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean (true/false)")


def _require_positive(**values: float) -> None:
    for name, value in values.items():
        if value <= 0:
            raise ValueError(f"{name} must be > 0")


@dataclass(frozen=True)
class KafkaSettings:
    """Producer and topic settings. ``acks=all`` is not configurable (see kafka_producer)."""

    bootstrap_servers: tuple[str, ...] = ("localhost:9092",)
    client_id: str = "incident-ingestion"
    signals_topic: str = "incident.signals"
    topic_partitions: int = 3
    topic_replication_factor: int = 1
    create_topic: bool = True
    request_timeout_ms: int = 10_000
    delivery_timeout_ms: int = 30_000
    max_block_ms: int = 10_000

    def __post_init__(self) -> None:
        if not self.bootstrap_servers or not all(s.strip() for s in self.bootstrap_servers):
            raise ValueError("bootstrap_servers must be a non-empty list of host:port")
        if not self.signals_topic.strip():
            raise ValueError("signals_topic must be non-empty")
        _require_positive(
            topic_partitions=self.topic_partitions,
            topic_replication_factor=self.topic_replication_factor,
            request_timeout_ms=self.request_timeout_ms,
            delivery_timeout_ms=self.delivery_timeout_ms,
            max_block_ms=self.max_block_ms,
        )
        if self.delivery_timeout_ms < self.request_timeout_ms:
            raise ValueError("delivery_timeout_ms must be >= request_timeout_ms")

    @property
    def max_publish_seconds(self) -> float:
        """Upper bound on one ``publish`` call: metadata wait + delivery + 1 s slack."""
        return (self.max_block_ms + self.delivery_timeout_ms) / 1000 + 1.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> KafkaSettings:
        servers = _str(env, "KAFKA_BOOTSTRAP_SERVERS", "localhost:9092")
        return cls(
            bootstrap_servers=tuple(s.strip() for s in servers.split(",") if s.strip()),
            client_id=_str(env, "KAFKA_CLIENT_ID", cls.client_id),
            signals_topic=_str(env, "KAFKA_SIGNALS_TOPIC", cls.signals_topic),
            topic_partitions=_int(env, "KAFKA_TOPIC_PARTITIONS", cls.topic_partitions),
            topic_replication_factor=_int(
                env, "KAFKA_TOPIC_REPLICATION_FACTOR", cls.topic_replication_factor
            ),
            create_topic=_bool(env, "KAFKA_CREATE_TOPIC", cls.create_topic),
            request_timeout_ms=_int(env, "KAFKA_REQUEST_TIMEOUT_MS", cls.request_timeout_ms),
            delivery_timeout_ms=_int(env, "KAFKA_DELIVERY_TIMEOUT_MS", cls.delivery_timeout_ms),
            max_block_ms=_int(env, "KAFKA_MAX_BLOCK_MS", cls.max_block_ms),
        )


@dataclass(frozen=True)
class PostgresSettings:
    host: str = "localhost"
    port: int = 5432
    user: str = "incident"
    password: str = field(default="incident", repr=False)
    database: str = "incidents"
    connect_timeout_seconds: int = 5

    def __post_init__(self) -> None:
        _require_positive(port=self.port, connect_timeout_seconds=self.connect_timeout_seconds)

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> PostgresSettings:
        return cls(
            host=_str(env, "POSTGRES_HOST", cls.host),
            port=_int(env, "POSTGRES_PORT", cls.port),
            user=_str(env, "POSTGRES_USER", cls.user),
            password=_str(env, "POSTGRES_PASSWORD", "incident"),
            database=_str(env, "POSTGRES_DB", cls.database),
            connect_timeout_seconds=_int(
                env, "POSTGRES_CONNECT_TIMEOUT_SECONDS", cls.connect_timeout_seconds
            ),
        )


@dataclass(frozen=True)
class OutboxSettings:
    """Outbox worker tuning. Retry delay for attempt n is
    ``min(backoff_max, backoff_base * 2**(n-1))``, then jittered into [50%, 100%]."""

    poll_interval_seconds: float = 1.0
    batch_size: int = 100
    lease_seconds: float = 120.0
    max_attempts: int = 10
    backoff_base_seconds: float = 1.0
    backoff_max_seconds: float = 300.0
    create_schema: bool = True

    def __post_init__(self) -> None:
        _require_positive(
            poll_interval_seconds=self.poll_interval_seconds,
            batch_size=self.batch_size,
            lease_seconds=self.lease_seconds,
            max_attempts=self.max_attempts,
            backoff_base_seconds=self.backoff_base_seconds,
            backoff_max_seconds=self.backoff_max_seconds,
        )
        if self.backoff_max_seconds < self.backoff_base_seconds:
            raise ValueError("backoff_max_seconds must be >= backoff_base_seconds")

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> OutboxSettings:
        return cls(
            poll_interval_seconds=_float(
                env, "OUTBOX_POLL_INTERVAL_SECONDS", cls.poll_interval_seconds
            ),
            batch_size=_int(env, "OUTBOX_BATCH_SIZE", cls.batch_size),
            lease_seconds=_float(env, "OUTBOX_LEASE_SECONDS", cls.lease_seconds),
            max_attempts=_int(env, "OUTBOX_MAX_ATTEMPTS", cls.max_attempts),
            backoff_base_seconds=_float(
                env, "OUTBOX_BACKOFF_BASE_SECONDS", cls.backoff_base_seconds
            ),
            backoff_max_seconds=_float(env, "OUTBOX_BACKOFF_MAX_SECONDS", cls.backoff_max_seconds),
            create_schema=_bool(env, "OUTBOX_CREATE_SCHEMA", cls.create_schema),
        )


@dataclass(frozen=True)
class IngestionSettings:
    """Business-rule tuning for the ingestion pipeline (see ``services/``)."""

    default_environment: str = "production"
    max_future_skew_seconds: float = 300.0
    max_resolved_age_seconds: float = 7 * 24 * 3600.0
    max_payload_bytes: int = 1_048_576

    def __post_init__(self) -> None:
        if not self.default_environment.strip():
            raise ValueError("default_environment must be non-empty")
        _require_positive(
            max_future_skew_seconds=self.max_future_skew_seconds,
            max_resolved_age_seconds=self.max_resolved_age_seconds,
            max_payload_bytes=self.max_payload_bytes,
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> IngestionSettings:
        return cls(
            default_environment=_str(env, "INGEST_DEFAULT_ENVIRONMENT", cls.default_environment),
            max_future_skew_seconds=_float(env, "INGEST_MAX_FUTURE_SKEW_SECONDS", cls.max_future_skew_seconds),
            max_resolved_age_seconds=_float(
                env, "INGEST_MAX_RESOLVED_AGE_SECONDS", cls.max_resolved_age_seconds
            ),
            max_payload_bytes=_int(env, "INGEST_MAX_PAYLOAD_BYTES", cls.max_payload_bytes),
        )
