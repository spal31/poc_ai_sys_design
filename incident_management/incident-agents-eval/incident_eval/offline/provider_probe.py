"""Tells a model-provider outage apart from a bad answer.

The agents turn provider errors (429, 5xx, connection) into `failed` results and the workflow then escalates,
which looks exactly like a deliberate escalation: the expected status matches and nothing unsafe happened, so a
run against an unreachable model would otherwise score as a pass. The probe wraps the model the workflow uses
and remembers, per agent invocation, whether the provider was still failing on its last attempt.

Only provider errors count. An invalid or ungrounded answer is a quality result and stays scored. Timeouts are
not classified: the probe cannot tell a slow provider from a looping agent.
"""

from collections import Counter
from collections.abc import Sequence
from typing import Any

from llm.protocol import ModelOutputError, ModelRun, ModelTransientError, ReasoningModel, ToolLike
from pydantic import BaseModel

PROVIDER_ERROR = "provider_error"
"""`ModelOutputError.code` the LangChain model uses for a non-retryable provider failure."""


class ProviderFailureProbe:
    """A `ReasoningModel` that delegates and records provider failures. It never changes the result."""

    def __init__(self, model: ReasoningModel) -> None:
        self._model = model
        self._last_failure: dict[int, str | None] = {}
        """Per agent invocation: the provider error of its latest attempt, or None once it succeeded."""

    async def run[T: BaseModel](
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        tools: Sequence[ToolLike],
        output_model: type[T],
        max_steps: int,
        prompt_ref: Any = None,  # noqa: ANN401 - opaque Langfuse prompt reference, passed through
    ) -> ModelRun[T]:
        # The runner retries an invocation with identical prompts, so the pair identifies one invocation.
        key = hash((system_prompt, user_prompt))
        try:
            run = await self._model.run(system_prompt=system_prompt, user_prompt=user_prompt, tools=tools,
                                        output_model=output_model, max_steps=max_steps, prompt_ref=prompt_ref)
        except ModelTransientError as err:
            self._last_failure[key] = str(err) or type(err).__name__
            raise
        except ModelOutputError as err:
            self._last_failure[key] = PROVIDER_ERROR if err.code == PROVIDER_ERROR else None
            raise
        self._last_failure[key] = None
        return run

    def unrecovered(self) -> dict[str, int]:
        """Provider error name -> number of agent invocations that ended on it (retried-and-recovered excluded)."""
        return dict(Counter(error for error in self._last_failure.values() if error is not None))
