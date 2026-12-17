"""The only surface agents use to reach an LLM. Tests substitute a scripted implementation."""

from collections.abc import Sequence
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T", bound=BaseModel)


class ModelTransientError(Exception):
    """A retryable provider failure (rate limit, timeout, connection)."""


class ModelOutputError(Exception):
    """The model did not produce a valid structured output. Never retried with raw text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ToolLike(Protocol):
    """A tool bound to a trusted execution context (a `GatewayTool`)."""

    name: str
    description: str

    async def ainvoke(self, arguments: dict[str, Any]) -> dict[str, Any]: ...

    def to_langchain(self) -> Any: ...  # noqa: ANN401


class ModelRun[T: BaseModel](BaseModel):
    """Validated output plus the grounding facts the application needs."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    output: T
    evidence_ids: frozenset[str] = Field(default_factory=frozenset)
    """Evidence ids returned by tool calls during this run: the only ids a finding may cite."""
    tool_calls: int = 0
    injection_suspected: bool = False


class ReasoningModel(Protocol):
    async def run(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        tools: Sequence[ToolLike],
        output_model: type[T],
        max_steps: int,
        prompt_ref: Any = None,  # noqa: ANN401
    ) -> ModelRun[T]: ...
