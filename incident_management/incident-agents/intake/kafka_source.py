"""Kafka consumer loop for `incident.signals`. The only module that imports `kafka`.

Offsets are committed by hand after each message is handled (at-least-once; `SignalProcessor` dedupes).
One record per poll, because a run calls an LLM and can take minutes: `max_poll_interval_ms` is raised so
the group does not rebalance mid-run. A message whose handling raises is logged and committed so one bad
event cannot block its partition; workflow failures normally surface as an `escalated` outcome, not an exception.
"""

import asyncio
import logging
from collections.abc import Callable

from config import PlatformSettings
from intake.processor import SignalProcessor

logger = logging.getLogger(__name__)
MAX_POLL_INTERVAL_MS = 1_800_000


def build_consumer(settings: PlatformSettings):  # noqa: ANN201 - kafka types are imported lazily
    from kafka import KafkaConsumer

    return KafkaConsumer(
        settings.signals_topic,
        bootstrap_servers=[s.strip() for s in settings.kafka_bootstrap_servers.split(",") if s.strip()],
        group_id=settings.consumer_group,
        client_id="incident-agents",
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        max_poll_records=1,
        max_poll_interval_ms=MAX_POLL_INTERVAL_MS,
    )


async def consume(
    consumer,  # noqa: ANN001
    processor: SignalProcessor,
    *,
    should_stop: Callable[[], bool] = lambda: False,
    poll_timeout_ms: int = 1000,
) -> None:
    try:
        while not should_stop():
            batches = await asyncio.to_thread(consumer.poll, timeout_ms=poll_timeout_ms, max_records=1)
            for records in batches.values():
                for record in records:
                    try:
                        await processor.process(record.value)
                    except Exception:  # noqa: BLE001 - keep consuming; log the class only
                        logger.exception("handling %s[%s]@%s failed", record.topic, record.partition, record.offset)
                    await asyncio.to_thread(consumer.commit)
    finally:
        consumer.close()
