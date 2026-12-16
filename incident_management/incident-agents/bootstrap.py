"""Composition root: wires guardrails, memory, tools and context from settings.

The approval service is created by the human-in-the-loop layer and passed in; the
resulting `Platform` has no way to issue approvals, so agent-facing code cannot.

Application code (LangGraph nodes) calls `build_platform` once at startup.
"""

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from config import PlatformSettings
from context_engine import (
    DEFAULT_PROFILES,
    ContextAssembler,
    ContextBuilder,
    ContextCompressor,
    ContextProfileRegistry,
    ContextRanker,
    IncidentContextProvider,
    PostgresKnowledgeRetriever,
    RedisMemoryRetriever,
    TokenBudgetManager,
)
from guardrails import (
    ActionPolicyEngine,
    AgentOutputGuardrail,
    IncidentInputGuardrail,
    ApprovalStore,
    QueryGuardrail,
    ServiceInventory,
    ToolOutputGuardrail,
)
from memory import (
    ConsolidationService,
    InMemoryActiveMemory,
    InMemoryDurableKnowledge,
    InMemoryEvidenceLedger,
    MemoryService,
    load_runbooks,
)
from tool_platform import (
    InMemoryAuditService,
    ToolDiscoveryService,
    ToolFactory,
    ToolGateway,
    ToolPolicyEngine,
    ToolRegistry,
)
from tool_platform.adapters.infrastructure_adapter import Deployment, InfrastructureAdapter
from tool_platform.adapters.logs_adapter import LogsAdapter
from tool_platform.adapters.memory_adapter import MemoryAdapter
from tool_platform.adapters.metrics_adapter import MetricsAdapter
from tool_platform.adapters.remediation_adapter import RemediationAdapter, SimulationLedger
from tool_platform.adapters.telemetry_source import TelemetryCatalog
from tool_platform.gateway.action_gate import ActionGate
from tool_platform.tools.catalogue import build_registry
from tool_platform.tools.deps import ToolDeps

_MAX_WINDOW_MINUTES = {"metrics": 120, "logs": 60, "traces": 60, "infrastructure": 60, "memory": 60}


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Platform:
    settings: PlatformSettings
    inventory: ServiceInventory
    registry: ToolRegistry
    gateway: ToolGateway
    discovery: ToolDiscoveryService
    context_builder: ContextBuilder
    input_guardrail: IncidentInputGuardrail
    memory_service: MemoryService
    consolidation: ConsolidationService
    audit: InMemoryAuditService
    active: InMemoryActiveMemory
    durable: InMemoryDurableKnowledge
    evidence: InMemoryEvidenceLedger
    simulation: SimulationLedger
    remediation: RemediationAdapter


def build_platform(
    settings: PlatformSettings,
    *,
    scenario_dirs: Mapping[str, Path],
    clock: Callable[[], datetime] = _utc_now,
    monotonic: Callable[[], float] = time.monotonic,
    deployments: Mapping[str, Sequence[Deployment]] | None = None,
    initial_remediation_state: Mapping[str, Mapping[str, int]] | None = None,
    approvals: ApprovalStore,
) -> Platform:
    """Build the full platform on in-memory stores. Swap stores via the Protocols later."""
    root = settings.simulator_root
    inventory = ServiceInventory.from_topology_file(
        root / "topology" / "services.yaml", environments=(settings.environment,)
    )
    active = InMemoryActiveMemory(
        clock=clock,
        incident_ttl=timedelta(seconds=settings.active_incident_ttl_seconds),
        scratchpad_ttl=timedelta(seconds=settings.agent_scratchpad_ttl_seconds),
    )
    durable = InMemoryDurableKnowledge()
    evidence = InMemoryEvidenceLedger()
    agent_guardrail = AgentOutputGuardrail(evidence, inventory)
    memory_service = MemoryService(active, agent_guardrail, clock=clock)
    memory_adapter = MemoryAdapter(active, durable, memory_service, inventory)

    catalog = TelemetryCatalog(scenario_dirs)
    simulation = SimulationLedger()
    remediation = RemediationAdapter(
        simulation, {k: dict(v) for k, v in (initial_remediation_state or {}).items()}
    )
    action_policy = ActionPolicyEngine()
    deps = ToolDeps(
        inventory=inventory,
        metrics=MetricsAdapter(catalog),
        logs=LogsAdapter(catalog),
        infrastructure=InfrastructureAdapter(inventory, deployments=deployments),
        memory=memory_adapter,
        remediation=remediation,
        action_policy=action_policy,
        evidence=evidence,
        clock=clock,
        environments=(settings.environment,),
    )
    registry = build_registry(deps)
    policy = ToolPolicyEngine()
    audit = InMemoryAuditService()
    gateway = ToolGateway(
        registry=registry,
        policy=policy,
        query_guardrail=QueryGuardrail(max_window_minutes_by_category=_MAX_WINDOW_MINUTES),
        output_guardrail=ToolOutputGuardrail(max_chars=settings.max_tool_output_chars),
        action_gate=ActionGate(
            action_policy, approvals, simulation_passed=simulation.passed, clock=clock
        ),
        audit=audit,
        evidence=evidence,
        clock=clock,
        monotonic=monotonic,
        max_calls_per_execution=settings.max_tool_calls_per_execution,
    )

    redis_retriever = RedisMemoryRetriever(active, evidence)
    postgres_retriever = PostgresKnowledgeRetriever(durable)
    context_builder = ContextBuilder(
        profiles=ContextProfileRegistry(
            DEFAULT_PROFILES,
            redis_types=redis_retriever.supported_types,
            postgres_types=postgres_retriever.supported_types,
        ),
        active=active,
        incident_provider=IncidentContextProvider(inventory),
        redis_retriever=redis_retriever,
        postgres_retriever=postgres_retriever,
        ranker=ContextRanker(),
        compressor=ContextCompressor(),
        token_manager=TokenBudgetManager(
            model_window_tokens=settings.model_window_tokens,
            instruction_reserve=settings.instruction_reserve_tokens,
            output_reserve=settings.output_reserve_tokens,
        ),
        assembler=ContextAssembler(),
        dependency_timeout_seconds=settings.dependency_timeout_seconds,
    )

    async def incident_exists(incident_id: str) -> bool:
        return await active.get_metadata(incident_id) is not None

    return Platform(
        settings=settings,
        inventory=inventory,
        registry=registry,
        gateway=gateway,
        discovery=ToolDiscoveryService(registry, policy, ToolFactory(gateway)),
        context_builder=context_builder,
        input_guardrail=IncidentInputGuardrail(
            inventory,
            incident_exists=incident_exists,
            max_payload_bytes=settings.max_incident_payload_bytes,
            max_window=timedelta(hours=settings.max_investigation_window_hours),
        ),
        memory_service=memory_service,
        consolidation=ConsolidationService(active, durable, clock=clock),
        audit=audit,
        active=active,
        durable=durable,
        evidence=evidence,
        simulation=simulation,
        remediation=remediation,
    )


async def seed_runbooks(platform: Platform) -> int:
    """Load the simulator runbooks into durable knowledge. Returns how many were loaded."""
    runbooks = load_runbooks(platform.settings.simulator_root / "runbooks")
    for runbook in runbooks:
        await platform.durable.upsert_runbook(runbook)
    return len(runbooks)
