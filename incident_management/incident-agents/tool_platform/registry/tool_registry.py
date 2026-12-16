"""Tool registry: metadata plus a trusted handler reference. Populated at startup only."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from tool_platform.gateway.execution_context import ToolExecutionContext
from tool_platform.registry.tool_metadata import ToolMetadata

# `Any` because each handler declares its own concrete input model; the gateway guarantees
# the argument is an instance of the registered input model.
ToolHandler = Callable[[Any, ToolExecutionContext], Awaitable[BaseModel]]


@dataclass(frozen=True)
class RegisteredTool:
    metadata: ToolMetadata
    handler: ToolHandler
    input_model: type[BaseModel]
    output_model: type[BaseModel]


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}
        self._frozen = False

    def register(
        self,
        metadata: ToolMetadata,
        handler: ToolHandler,
        input_model: type[BaseModel],
        output_model: type[BaseModel],
    ) -> None:
        if self._frozen:
            raise RuntimeError("Registry is frozen; tools register only during startup.")
        if metadata.tool_id in self._tools:
            raise ValueError(f"Duplicate tool: {metadata.tool_id}")
        self._tools[metadata.tool_id] = RegisteredTool(metadata, handler, input_model, output_model)

    def freeze(self) -> None:
        """Mark the registry ready. No tools can be added afterwards."""
        self._frozen = True

    def get(self, tool_id: str) -> RegisteredTool | None:
        return self._tools.get(tool_id)

    def list_tools(self) -> list[RegisteredTool]:
        return list(self._tools.values())
