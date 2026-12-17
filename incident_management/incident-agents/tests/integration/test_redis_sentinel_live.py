"""Live check against the docker-compose Redis Sentinel topology.

Skipped unless AGENTS_TEST_REDIS_SENTINELS is set, e.g. `localhost:26379,localhost:26380,localhost:26381`
(plus AGENTS_TEST_REDIS_ADDRESS_MAP=host.docker.internal=127.0.0.1 when that name does not resolve on the
host; after `docker compose up -d redis-master redis-replica redis-sentinel-1 redis-sentinel-2 redis-sentinel-3`).
Uses its own incident id and deletes its keys afterwards. Failover is not exercised here (it stops containers).
"""

import asyncio
import os
import uuid
from datetime import timedelta

import pytest

from config import PlatformSettings
from memory import RedisActiveMemory, VersionConflictError
from tests.conftest import FakeClock
from tests.unit.memory.test_redis_active_memory import make_finding, make_rca

SENTINELS = os.environ.get("AGENTS_TEST_REDIS_SENTINELS")
pytestmark = pytest.mark.skipif(not SENTINELS, reason="AGENTS_TEST_REDIS_SENTINELS not set")


def test_round_trip_through_sentinel() -> None:
    async def go() -> None:
        settings = PlatformSettings(
            redis_sentinels=SENTINELS or "", redis_address_map=os.environ.get("AGENTS_TEST_REDIS_ADDRESS_MAP", "")
        )
        store = RedisActiveMemory.from_sentinel(
            settings.sentinel_endpoints(),
            master_name=settings.redis_sentinel_master_name,
            address_map=settings.address_map(),
            clock=FakeClock(),
            incident_ttl=timedelta(minutes=5),
            scratchpad_ttl=timedelta(minutes=5),
        )
        incident_id = f"INC-LIVE-{uuid.uuid4().hex[:8]}".upper()
        try:
            finding = make_finding(incident_id=incident_id)
            assert await store.put_finding(finding) == finding
            assert await store.list_findings(incident_id) == [finding]
            assert (await store.set_summary(incident_id, "live", 0)).version == 1
            with pytest.raises(VersionConflictError):
                await store.set_summary(incident_id, "stale", 0)
            await store.append_event(incident_id, "live", {"ok": True})
            assert [e.sequence for e in await store.list_events(incident_id, 5)] == [1]
            await store.put_rca(make_rca().model_copy(update={"incident_id": incident_id}))
            assert (await store.get_rca(incident_id)) is not None
            await store.mark_resolved(incident_id)
        finally:
            async for key in store._redis.scan_iter(match=f"incident:{incident_id}:*"):  # noqa: SLF001
                await store._redis.delete(key)  # noqa: SLF001
            await store.aclose()

    asyncio.run(go())
