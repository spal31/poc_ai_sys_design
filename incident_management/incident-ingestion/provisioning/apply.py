"""Apply the declared infrastructure: ``python -m provisioning.apply [sql|kafka|all]`` (default ``all``).

Run from ``incident-ingestion/`` after ``docker compose up -d postgres kafka``. Idempotent. Once this has
run, set ``OUTBOX_CREATE_SCHEMA=false``, ``INGEST_CREATE_SCHEMA=false`` and ``KAFKA_CREATE_TOPIC=false`` so the
services stop creating infrastructure themselves.
"""

from __future__ import annotations

import argparse
import logging

from core.config import KafkaSettings, PostgresSettings
from provisioning import load_consumer_groups, load_statements, load_topics, sql_files

logger = logging.getLogger("provisioning")


def apply_sql(settings: PostgresSettings) -> list[str]:
    """Run every ``sql/*.sql`` file in order, each in one transaction. Returns the file names applied."""
    import pg8000.dbapi  # lazy: tests and importers need no driver

    conn = pg8000.dbapi.connect(
        host=settings.host, port=settings.port, user=settings.user, password=settings.password,
        database=settings.database, timeout=settings.connect_timeout_seconds,
    )
    applied: list[str] = []
    try:
        for path in sql_files():
            cur = conn.cursor()
            try:
                for statement in load_statements(path.name):
                    cur.execute(statement)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                cur.close()
            logger.info("applied %s", path.name)
            applied.append(path.name)
    finally:
        conn.close()
    return applied


def apply_kafka(settings: KafkaSettings) -> dict[str, bool]:
    """Create declared topics and validate the consumer-group registry against them."""
    from messaging.kafka_producer import create_topics

    topics = load_topics()
    groups = load_consumer_groups(topics=topics)  # raises if a group uses an undeclared topic
    created = create_topics(settings, topics)
    for g in groups:
        logger.info("consumer group %s -> %s (created on first join)", g.group_id, ", ".join(g.topics))
    return created


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("target", nargs="?", choices=["sql", "kafka", "all"], default="all")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.target in ("sql", "all"):
        apply_sql(PostgresSettings.from_env())
    if args.target in ("kafka", "all"):
        apply_kafka(KafkaSettings.from_env())


if __name__ == "__main__":
    main()
