"""Context Builder: an internal service called by LangGraph before an agent runs."""

import asyncio
import logging
from collections.abc import Awaitable

from context_engine.context_assembler import ContextAssembler
from context_engine.context_compressor import ContextCompressor
from context_engine.context_profiles import ContextProfileRegistry
from context_engine.context_ranker import ContextRanker
from context_engine.context_schemas import AgentContext, ContextItem
from context_engine.providers.incident_context_provider import IncidentContextProvider
from context_engine.providers.postgres_knowledge_retriever import PostgresKnowledgeRetriever
from context_engine.providers.redis_memory_retriever import RedisMemoryRetriever
from context_engine.token_budget_manager import TokenBudgetManager
from contracts.incident import IncidentMetadata
from memory.errors import MemoryUnavailableError
from memory.protocols import ActiveMemoryStore

logger = logging.getLogger(__name__)

MAX_TASK_CHARS = 300
_RUNBOOK_TYPES = frozenset({"relevant_runbooks", "rollback_procedures"})


class ContextBuildError(Exception):
    """The context cannot be built. Carries a stable code and no payload values."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ContextBuilder:
    def __init__(
        self,
        *,
        profiles: ContextProfileRegistry,
        active: ActiveMemoryStore,
        incident_provider: IncidentContextProvider,
        redis_retriever: RedisMemoryRetriever,
        postgres_retriever: PostgresKnowledgeRetriever,
        ranker: ContextRanker,
        compressor: ContextCompressor,
        token_manager: TokenBudgetManager,
        assembler: ContextAssembler,
        dependency_timeout_seconds: float,
    ) -> None:
        self._profiles = profiles
        self._active = active
        self._incident_provider = incident_provider
        self._redis = redis_retriever
        self._postgres = postgres_retriever
        self._ranker = ranker
        self._compressor = compressor
        self._tokens = token_manager
        self._assembler = assembler
        self._timeout = dependency_timeout_seconds

    async def build_context(self, agent_id: str, incident_id: str, task: str) -> AgentContext:
        if not task or len(task) > MAX_TASK_CHARS:
            raise ContextBuildError("invalid_task")
        profile = self._profiles.get(agent_id)
        if profile is None:
            raise ContextBuildError("unknown_agent_profile")
        metadata = await self._load_metadata(incident_id)

        redis_jobs = [
            self._guarded(f"redis:{kind}", self._redis.retrieve(kind, incident_id, agent_id), incident_id)
            for kind in profile.redis
        ]
        postgres_jobs = [
            self._guarded(f"postgres:{kind}", self._postgres.retrieve(kind, metadata, task), incident_id)
            for kind in profile.postgres
            if profile.include_runbooks or kind not in _RUNBOOK_TYPES
        ]
        results = await asyncio.gather(*redis_jobs, *postgres_jobs)
        candidates: list[ContextItem] = [item for _, items in results for item in items or ()]
        unavailable = [source for source, items in results if items is None]

        ranked = self._ranker.rank(candidates, task=task)
        compressed = self._compressor.compress(
            ranked,
            budget=self._tokens.context_budget(profile),
            must_keep_kinds=profile.must_keep_kinds,
        )
        return self._assembler.assemble(
            profile=profile,
            metadata=metadata,
            task=task,
            incident_metadata=self._incident_provider.incident_metadata(metadata),
            service_metadata=self._incident_provider.service_metadata(metadata),
            items=compressed.items,
            unavailable=unavailable,
            truncated=compressed.truncated,
            tokens=compressed.tokens,
        )

    async def _load_metadata(self, incident_id: str) -> IncidentMetadata:
        try:
            async with asyncio.timeout(self._timeout):
                metadata = await self._active.get_metadata(incident_id)
        except (MemoryUnavailableError, TimeoutError) as err:
            raise ContextBuildError("active_memory_unavailable") from err
        if metadata is None:
            raise ContextBuildError("unknown_incident")
        return metadata

    async def _guarded(
        self, source: str, retrieval: Awaitable[list[ContextItem]], incident_id: str
    ) -> tuple[str, list[ContextItem] | None]:
        """Return (source, items). items is None when the source failed: unavailable is not empty."""
        try:
            async with asyncio.timeout(self._timeout):
                return source, await retrieval
        except (MemoryUnavailableError, TimeoutError):
            logger.warning("context_source_unavailable source=%s incident_id=%s", source, incident_id)
            return source, None

