"""ActiveMemoryStore contract tests run against both stores, plus Redis-only behavior.

Redis is `fakeredis` with Lua support, so no server or network is needed. A live Sentinel check is in
`tests/integration/test_redis_sentinel_live.py` (skipped unless AGENTS_TEST_REDIS_SENTINELS is set).
"""

import asyncio
import functools
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

import fakeredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from bootstrap import build_active_memory
from config import PlatformSettings
from contracts.findings import AgentFinding
from contracts.incident import IncidentMetadata, IncidentStatus
from contracts.rca import RcaReport, RejectedHypothesis
from memory import (
    ActiveMemoryStore,
    InMemoryActiveMemory,
    MemoryUnavailableError,
    RedisActiveMemory,
    VersionConflictError,
)
from memory.active_memory import MAX_EVENTS, MAX_FINDINGS
from memory.errors import CapacityExceededError
from tests.conftest import INCIDENT_ID, FakeClock

T = TypeVar("T")
INCIDENT_TTL = timedelta(days=7)
SCRATCHPAD_TTL = timedelta(hours=1)


def make_finding(finding_id: str = "FND-1", **overrides: Any) -> AgentFinding:
    base: dict[str, Any] = dict(
        finding_id=finding_id, incident_id=INCIDENT_ID, agent_id="metrics_investigator", service="payment-api",
        category="metrics", observation="DB pool at 100%", evidence_refs=["MET-1"], confidence=0.9,
        created_at=datetime(2026, 12, 8, 11, 0, tzinfo=UTC),
    )
    base.update(overrides)
    return AgentFinding.model_validate(base)


def make_rca() -> RcaReport:
    return RcaReport(
        rca_id="RCA-1", incident_id=INCIDENT_ID, service="payment-api", root_cause="Pool exhaustion " * 3,
        supporting_finding_ids=["FND-1"], supporting_evidence=["MET-1"], confidence=0.85,
        rejected_hypotheses=[RejectedHypothesis(hypothesis="bad deploy", reason="no deployments", evidence_refs=[])],
        created_at=datetime(2026, 12, 8, 11, 0, tzinfo=UTC),
    )


@pytest.fixture
def fake_redis() -> fakeredis.FakeAsyncRedis:
    return fakeredis.FakeAsyncRedis(decode_responses=True)


def sync(test: Callable[..., Coroutine[Any, Any, None]]) -> Callable[..., None]:
    """Run an async test body on its own event loop (pytest-asyncio is not a dependency)."""

    @functools.wraps(test)
    def wrapper(*args: Any, **kwargs: Any) -> None:
        asyncio.run(test(*args, **kwargs))

    return wrapper


@pytest.fixture(params=["memory", "redis"])
def store(request: pytest.FixtureRequest, clock: FakeClock) -> ActiveMemoryStore:
    if request.param == "memory":
        return InMemoryActiveMemory(clock=clock, incident_ttl=INCIDENT_TTL, scratchpad_ttl=SCRATCHPAD_TTL)
    client = fakeredis.FakeAsyncRedis(decode_responses=True)
    return RedisActiveMemory(client, clock=clock, incident_ttl=INCIDENT_TTL, scratchpad_ttl=SCRATCHPAD_TTL)


def run(coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


# -- contract: identical behavior on both stores ---------------------------------------------------
def test_metadata_round_trip_and_missing(store: ActiveMemoryStore, incident: IncidentMetadata) -> None:
    async def go() -> None:
        assert await store.get_metadata(INCIDENT_ID) is None
        await store.put_metadata(incident)
        assert await store.get_metadata(INCIDENT_ID) == incident

    run(go())


def test_sections_are_allowlisted(store: ActiveMemoryStore) -> None:
    async def go() -> None:
        await store.put_section(INCIDENT_ID, "context", {"a": [1, 2], "b": {"c": "d"}})
        assert await store.get_section(INCIDENT_ID, "context") == {"a": [1, 2], "b": {"c": "d"}}
        assert await store.get_section(INCIDENT_ID, "baseline") is None
        with pytest.raises(ValueError):
            await store.put_section(INCIDENT_ID, "not_a_section", {})
        with pytest.raises(ValueError):
            await store.get_section(INCIDENT_ID, "not_a_section")

    run(go())


def test_findings_idempotent_conflicting_and_sorted(store: ActiveMemoryStore) -> None:
    async def go() -> None:
        first = make_finding("FND-2", created_at=datetime(2026, 12, 8, 11, 2, tzinfo=UTC))
        second = make_finding("FND-1")
        assert await store.put_finding(first) == first
        assert await store.put_finding(first) == first  # same finding again: no-op
        await store.put_finding(second)
        assert [f.finding_id for f in await store.list_findings(INCIDENT_ID)] == ["FND-1", "FND-2"]
        with pytest.raises(VersionConflictError):
            await store.put_finding(make_finding("FND-1", observation="something else"))
        assert await store.list_findings("INC-OTHER") == []

    run(go())


def test_findings_are_capped(store: ActiveMemoryStore) -> None:
    async def go() -> None:
        for number in range(MAX_FINDINGS):
            await store.put_finding(make_finding(f"FND-{number}"))
        with pytest.raises(CapacityExceededError):
            await store.put_finding(make_finding("FND-OVER"))
        await store.put_finding(make_finding("FND-0"))  # an existing finding is still accepted

    run(go())


def test_summary_optimistic_concurrency(store: ActiveMemoryStore) -> None:
    async def go() -> None:
        assert await store.get_summary(INCIDENT_ID) is None
        first = await store.set_summary(INCIDENT_ID, "one", 0)
        assert first.version == 1 and (await store.get_summary(INCIDENT_ID)) == first
        with pytest.raises(VersionConflictError):
            await store.set_summary(INCIDENT_ID, "stale", 0)
        assert (await store.set_summary(INCIDENT_ID, "two", 1)).version == 2
        agent = await store.set_agent_summary("master", INCIDENT_ID, "mine", 0)
        assert agent.version == 1
        assert await store.get_agent_summary("logs_investigator", INCIDENT_ID) is None
        with pytest.raises(VersionConflictError):
            await store.set_agent_summary("master", INCIDENT_ID, "stale", 0)

    run(go())


def test_events_ordered_limited_and_bounded(store: ActiveMemoryStore) -> None:
    async def go() -> None:
        assert await store.list_events(INCIDENT_ID, 10) == []
        for number in range(MAX_EVENTS + 5):
            await store.append_event(INCIDENT_ID, "step", {"n": number})
        last = await store.list_events(INCIDENT_ID, 3)
        assert [e.data["n"] for e in last] == [MAX_EVENTS + 2, MAX_EVENTS + 3, MAX_EVENTS + 4]
        assert [e.sequence for e in last] == [MAX_EVENTS + 3, MAX_EVENTS + 4, MAX_EVENTS + 5]
        assert len(await store.list_events(INCIDENT_ID, MAX_EVENTS * 2)) == MAX_EVENTS

    run(go())


def test_event_with_empty_data_round_trips(store: ActiveMemoryStore) -> None:
    async def go() -> None:
        await store.append_event(INCIDENT_ID, "empty", {})
        [event] = await store.list_events(INCIDENT_ID, 5)
        assert event.data == {} and event.event_type == "empty" and event.at.tzinfo is not None

    run(go())


def test_rca_round_trip(store: ActiveMemoryStore) -> None:
    async def go() -> None:
        assert await store.get_rca(INCIDENT_ID) is None
        await store.put_rca(make_rca())
        assert await store.get_rca(INCIDENT_ID) == make_rca()

    run(go())


def test_mark_resolved_sets_status(store: ActiveMemoryStore, incident: IncidentMetadata) -> None:
    async def go() -> None:
        await store.put_metadata(incident)
        await store.mark_resolved(INCIDENT_ID)
        metadata = await store.get_metadata(INCIDENT_ID)
        assert metadata is not None and metadata.status is IncidentStatus.RESOLVED
        await store.mark_resolved("INC-UNKNOWN")  # no metadata: harmless

    run(go())


# -- Redis only: TTLs, key layout, failures, wiring ---------------------------------------------
def redis_store(client: fakeredis.FakeAsyncRedis, clock: Callable[[], datetime]) -> RedisActiveMemory:
    return RedisActiveMemory(client, clock=clock, incident_ttl=INCIDENT_TTL, scratchpad_ttl=SCRATCHPAD_TTL)


@sync
async def test_every_key_has_a_ttl_and_uses_the_documented_layout(
    fake_redis: fakeredis.FakeAsyncRedis, clock: FakeClock, incident: IncidentMetadata
) -> None:
    store = redis_store(fake_redis, clock)
    await store.put_metadata(incident)
    await store.put_section(INCIDENT_ID, "context", {"k": "v"})
    await store.put_finding(make_finding())
    await store.set_summary(INCIDENT_ID, "s", 0)
    await store.append_event(INCIDENT_ID, "e", {})
    await store.put_rca(make_rca())
    await store.set_agent_summary("master", INCIDENT_ID, "scratch", 0)

    keys_found = {key async for key in fake_redis.scan_iter(match="*")}
    assert keys_found == {
        f"incident:{INCIDENT_ID}:{suffix}"
        for suffix in ("metadata", "context", "findings", "summary", "events", "events:seq", "rca")
    } | {f"agent:master:session:{INCIDENT_ID}"}
    for key in keys_found:
        ttl = await fake_redis.ttl(key)
        expected = int(SCRATCHPAD_TTL.total_seconds()) if key.startswith("agent:") else int(INCIDENT_TTL.total_seconds())
        assert 0 < ttl <= expected, key


@sync
async def test_mark_resolved_refreshes_incident_keys_only_for_that_incident(
    fake_redis: fakeredis.FakeAsyncRedis, clock: FakeClock, incident: IncidentMetadata
) -> None:
    store = redis_store(fake_redis, clock)
    other = incident.model_copy(update={"incident_id": "INC-2002"})
    await store.put_metadata(incident)
    await store.put_metadata(other)
    await store.put_finding(make_finding())
    for key in (f"incident:{INCIDENT_ID}:findings", "incident:INC-2002:metadata"):
        await fake_redis.expire(key, 60)

    await store.mark_resolved(INCIDENT_ID)

    full = int(INCIDENT_TTL.total_seconds())
    assert await fake_redis.ttl(f"incident:{INCIDENT_ID}:findings") > full - 5
    assert await fake_redis.ttl(f"incident:{INCIDENT_ID}:metadata") > full - 5
    assert await fake_redis.ttl("incident:INC-2002:metadata") <= 60  # untouched


@sync
async def test_summary_text_over_the_bound_is_rejected_before_writing(
    fake_redis: fakeredis.FakeAsyncRedis, clock: FakeClock
) -> None:
    store = redis_store(fake_redis, clock)
    with pytest.raises(ValueError):
        await store.set_summary(INCIDENT_ID, "x" * 4001, 0)
    assert await store.get_summary(INCIDENT_ID) is None


@sync
async def test_two_concurrent_writers_only_one_wins_the_summary(
    fake_redis: fakeredis.FakeAsyncRedis, clock: FakeClock
) -> None:
    store = redis_store(fake_redis, clock)
    results = await asyncio.gather(
        store.set_summary(INCIDENT_ID, "a", 0), store.set_summary(INCIDENT_ID, "b", 0), return_exceptions=True
    )
    assert sum(isinstance(r, VersionConflictError) for r in results) == 1
    assert (await store.get_summary(INCIDENT_ID)).version == 1  # type: ignore[union-attr]


class _BrokenRedis:
    """Every command fails, as during a master failover or a network partition."""

    def register_script(self, _script: str) -> Callable[..., Any]:
        async def call(**_: Any) -> Any:  # noqa: ANN401
            raise RedisConnectionError("master unreachable at 10.0.0.5 password=hunter2")

        return call

    def __getattr__(self, _name: str) -> Callable[..., Any]:
        async def call(*_: Any, **__: Any) -> Any:  # noqa: ANN401
            raise RedisConnectionError("master unreachable at 10.0.0.5 password=hunter2")

        return call


@sync
async def test_outage_is_unavailable_not_empty_and_leaks_no_details(clock: FakeClock, incident: IncidentMetadata) -> None:
    store = redis_store(_BrokenRedis(), clock)  # type: ignore[arg-type]
    operations = [
        store.get_metadata(INCIDENT_ID),
        store.put_metadata(incident),
        store.list_findings(INCIDENT_ID),
        store.put_finding(make_finding()),
        store.get_summary(INCIDENT_ID),
        store.set_summary(INCIDENT_ID, "x", 0),
        store.append_event(INCIDENT_ID, "e", {}),
        store.list_events(INCIDENT_ID, 5),
        store.mark_resolved(INCIDENT_ID),
    ]
    for operation in operations:
        with pytest.raises(MemoryUnavailableError) as raised:
            await operation
        assert "hunter2" not in str(raised.value) and "10.0.0.5" not in str(raised.value)


@sync
async def test_timeout_is_unavailable(clock: FakeClock) -> None:
    class Slow:
        def register_script(self, _script: str) -> Callable[..., Any]:
            return lambda **_: None

        async def get(self, _key: str) -> str:
            raise TimeoutError

    store = redis_store(Slow(), clock)  # type: ignore[arg-type]
    with pytest.raises(MemoryUnavailableError):
        await store.get_metadata(INCIDENT_ID)


def test_from_sentinel_makes_no_connection_and_close_is_safe(clock: FakeClock) -> None:
    async def go() -> None:
        store = RedisActiveMemory.from_sentinel(
            [("127.0.0.1", 1), ("127.0.0.1", 2)],  # nothing listens here: construction must not touch the network
            master_name="incident-master",
            clock=clock,
            incident_ttl=INCIDENT_TTL,
            scratchpad_ttl=SCRATCHPAD_TTL,
            password="secret",
            socket_timeout=0.2,
        )
        with pytest.raises(MemoryUnavailableError) as raised:
            await store.get_metadata(INCIDENT_ID)  # no sentinel reachable
        assert "secret" not in str(raised.value)
        await store.aclose()

    run(go())


# -- configuration and wiring ----------------------------------------------------------------
def test_settings_default_to_in_memory_backend() -> None:
    assert PlatformSettings().active_memory_backend == "memory"


def test_sentinel_endpoints_parse() -> None:
    settings = PlatformSettings(redis_sentinels="s1:26379, s2:26380")
    assert settings.sentinel_endpoints() == [("s1", 26379), ("s2", 26380)]


@pytest.mark.parametrize("bad", ["", "nohost", "host:", ":26379", "host:abc", "host:70000", "a:1,,b:2"])
def test_invalid_sentinels_fail_at_startup(bad: str) -> None:
    with pytest.raises(ValueError):
        PlatformSettings(redis_sentinels=bad)


def test_env_selects_redis_and_password_is_secret(monkeypatch: pytest.MonkeyPatch, clock: FakeClock) -> None:
    monkeypatch.setenv("AGENTS_ACTIVE_MEMORY_BACKEND", "redis")
    monkeypatch.setenv("AGENTS_REDIS_SENTINELS", "sentinel-a:26379,sentinel-b:26379")
    monkeypatch.setenv("AGENTS_REDIS_PASSWORD", "topsecret")
    settings = PlatformSettings.from_env()
    assert "topsecret" not in repr(settings)
    assert isinstance(build_active_memory(settings, clock), RedisActiveMemory)


def test_address_map_parses_and_rejects_garbage() -> None:
    assert PlatformSettings(redis_address_map="a=127.0.0.1, b=c").address_map() == {"a": "127.0.0.1", "b": "c"}
    assert PlatformSettings().address_map() == {}
    for bad in ("a", "a=", "=b"):
        with pytest.raises(ValueError):
            PlatformSettings(redis_address_map=bad)


def test_mapped_sentinel_rewrites_only_the_master_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from redis.asyncio.sentinel import Sentinel

    from memory.redis_active_memory import _MappedSentinel

    async def fake_discover(self: Sentinel, service_name: str) -> tuple[str, int]:
        return "host.docker.internal", 6379

    monkeypatch.setattr(Sentinel, "discover_master", fake_discover)
    mapped = _MappedSentinel([("127.0.0.1", 26379)], address_map={"host.docker.internal": "127.0.0.1"})
    assert run(mapped.discover_master("m")) == ("127.0.0.1", 6379)
    unmapped = _MappedSentinel([("127.0.0.1", 26379)], address_map={})
    assert run(unmapped.discover_master("m")) == ("host.docker.internal", 6379)


def test_unknown_backend_is_rejected() -> None:
    with pytest.raises(ValueError):
        PlatformSettings(active_memory_backend="sqlite")  # type: ignore[arg-type]


def test_build_active_memory_defaults_to_in_memory(clock: FakeClock) -> None:
    assert isinstance(build_active_memory(PlatformSettings(), clock), InMemoryActiveMemory)
