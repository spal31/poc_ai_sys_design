import pytest
from pydantic import BaseModel

from bootstrap import Platform
from contracts import agents
from contracts.incident import IncidentMetadata
from tests.conftest import incident_payload, make_context, run
from tool_platform import ToolPolicyEngine, ToolRegistry
from tool_platform.registry.registration import validate_registry
from tool_platform.registry.tool_metadata import RiskLevel, ToolMetadata
from tool_platform.tools.base import ToolInput, ToolOutput


class In(ToolInput):
    x: int = 1


class Out(ToolOutput):
    y: int = 1


def meta(tool_id: str = "demo_tool", **overrides: object) -> ToolMetadata:
    base = dict(
        tool_id=tool_id, name=tool_id, description="d", category="metrics",
        allowed_agents=("metrics_investigator",), risk_level=RiskLevel.LOW, read_only=True,
        allowed_environments=("simulator",),
    )
    base.update(overrides)
    return ToolMetadata.model_validate(base)


async def handler(args: In, context: object) -> Out:
    return Out()


def test_duplicate_registration_rejected() -> None:
    registry = ToolRegistry()
    registry.register(meta(), handler, In, Out)
    with pytest.raises(ValueError, match="Duplicate"):
        registry.register(meta(), handler, In, Out)


def test_registry_frozen_after_validation() -> None:
    registry = ToolRegistry()
    registry.register(meta(), handler, In, Out)
    validate_registry(registry)
    with pytest.raises(RuntimeError):
        registry.register(meta("other_tool"), handler, In, Out)


def test_sync_handler_rejected() -> None:
    registry = ToolRegistry()

    def sync_handler(args: In, context: object) -> Out:
        return Out()

    registry.register(meta(), sync_handler, In, Out)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="async"):
        validate_registry(registry)


def test_input_model_must_forbid_extra() -> None:
    class Loose(BaseModel):
        x: int = 1

    registry = ToolRegistry()
    registry.register(meta(), handler, Loose, Out)
    with pytest.raises(ValueError, match="extra"):
        validate_registry(registry)


def test_mutating_tool_must_be_executor_only() -> None:
    registry = ToolRegistry()
    registry.register(
        meta(category="remediation", read_only=False, risk_level=RiskLevel.HIGH), handler, In, Out
    )
    with pytest.raises(ValueError, match="executor-only"):
        validate_registry(registry)


def test_catalogue_registered_and_executor_isolated(platform: Platform) -> None:
    tools = {t.metadata.tool_id: t.metadata for t in platform.registry.list_tools()}
    assert tools["apply_approved_remediation"].allowed_agents == (agents.EXECUTOR,)
    for tool_id, metadata in tools.items():
        if tool_id != "apply_approved_remediation":
            assert agents.EXECUTOR not in metadata.allowed_agents


def names(platform: Platform, agent: str, categories: set[str]) -> set[str]:
    return {t.name for t in platform.discovery.discover(make_context(agent), categories)}


ALL = {"metrics", "logs", "traces", "memory", "infrastructure", "remediation"}


def test_metrics_investigator_sees_only_permitted_tools(platform: Platform) -> None:
    found = names(platform, agents.METRICS, ALL)
    assert {"get_db_pool_metrics", "query_prometheus", "get_recent_findings", "save_agent_finding"} <= found
    assert not found & {"search_application_logs", "simulate_remediation", "apply_approved_remediation", "search_runbooks"}


def test_remedy_cannot_discover_executor_tool(platform: Platform) -> None:
    found = names(platform, agents.REMEDY, ALL)
    assert "simulate_remediation" in found and "search_runbooks" in found
    assert "apply_approved_remediation" not in found


def test_category_filter_and_unknown_agent(platform: Platform) -> None:
    assert names(platform, agents.METRICS, {"logs"}) == set()
    assert names(platform, "rogue_agent", ALL) == set()


def test_disabled_tool_not_discovered(platform: Platform) -> None:
    disabled = meta(enabled=False)
    assert not ToolPolicyEngine().can_discover("metrics_investigator", "simulator", disabled)
    blocked = meta(risk_level=RiskLevel.BLOCKED)
    assert not ToolPolicyEngine().can_discover("metrics_investigator", "simulator", blocked)


def test_wrapper_calls_gateway_not_handler(platform: Platform) -> None:
    run(platform.active.put_metadata(IncidentMetadata.model_validate(incident_payload())))
    tool = next(t for t in platform.discovery.discover(make_context(agents.METRICS), {"metrics"}) if t.name == "get_db_pool_metrics")
    out = run(tool.ainvoke({"service": "payment-service", "time_window_minutes": 30}))
    assert out["status"] == "ok"
    assert len(platform.audit.events) == 1
    assert not hasattr(tool, "handler")


def test_langchain_wrapper_builds(platform: Platform) -> None:
    pytest.importorskip("langchain_core")
    tool = platform.discovery.discover(make_context(agents.METRICS), {"metrics"})[0]
    assert tool.to_langchain().name == tool.name
