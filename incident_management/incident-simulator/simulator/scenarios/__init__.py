from simulator.scenarios.base import Scenario
from simulator.scenarios.db_pool_exhaustion import DbPoolExhaustion
from simulator.scenarios.redis_memory_exhaustion import RedisMemoryExhaustion

SCENARIOS: dict[str, type[Scenario]] = {s.name: s for s in (DbPoolExhaustion, RedisMemoryExhaustion)}
