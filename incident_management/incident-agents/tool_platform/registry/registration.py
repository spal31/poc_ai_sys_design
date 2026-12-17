"""Registration decorator and startup consistency checks."""

import inspect
from collections.abc import Callable

from pydantic import BaseModel

from contracts import agents
from tool_platform.registry.tool_metadata import RiskLevel, ToolMetadata
from tool_platform.registry.tool_registry import ToolHandler, ToolRegistry


def register_tool(
    registry: ToolRegistry,
    metadata: ToolMetadata,
    input_model: type[BaseModel],
    output_model: type[BaseModel],
) -> Callable[[ToolHandler], ToolHandler]:
    """Decorator used while trusted tool modules are imported at startup."""

    def decorator(handler: ToolHandler) -> ToolHandler:
        registry.register(metadata, handler, input_model, output_model)
        return handler

    return decorator


def validate_registry(registry: ToolRegistry) -> None:
    """Reject inconsistent tools before the registry is marked ready."""
    for tool in registry.list_tools():
        meta = tool.metadata
        if not inspect.iscoroutinefunction(tool.handler):
            raise ValueError(f"{meta.tool_id}: handler must be async")
        if len(inspect.signature(tool.handler).parameters) != 2:
            raise ValueError(f"{meta.tool_id}: handler must accept (args, context)")
        if meta.name != meta.tool_id:
            raise ValueError(f"{meta.tool_id}: name must equal tool_id")
        if not tool.input_model.model_config.get("extra") == "forbid":
            raise ValueError(f"{meta.tool_id}: input model must forbid extra fields")
        if meta.mutates_infrastructure:
            if meta.risk_level is RiskLevel.LOW:
                raise ValueError(f"{meta.tool_id}: side-effecting tools cannot be low risk")
            if set(meta.allowed_agents) != {agents.EXECUTOR}:
                raise ValueError(f"{meta.tool_id}: side-effecting tools are executor-only")
        elif agents.EXECUTOR in meta.allowed_agents:
            raise ValueError(f"{meta.tool_id}: executor must not receive read tools")
    registry.freeze()
