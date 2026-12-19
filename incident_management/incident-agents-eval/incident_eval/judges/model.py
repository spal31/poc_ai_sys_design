"""The only surface the judges use to reach an LLM. Tests substitute a scripted implementation."""

from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


class JudgeModel(Protocol):
    name: str

    async def ajudge(self, *, system_prompt: str, user_content: str, output_model: type[T]) -> T: ...


class LangChainJudgeModel:
    """Structured-output judge over a LangChain chat model (`provider:model`, same factory as the agents)."""

    def __init__(self, chat_model: Any) -> None:  # noqa: ANN401 - provider-specific type
        self._chat = chat_model
        self.name = str(getattr(chat_model, "model_name", None) or getattr(chat_model, "model", None) or "unknown")

    async def ajudge(self, *, system_prompt: str, user_content: str, output_model: type[T]) -> T:
        structured = self._chat.with_structured_output(output_model)
        raw = await structured.ainvoke([("system", system_prompt), ("human", user_content)])
        return raw if isinstance(raw, output_model) else output_model.model_validate(raw)


def build_judge_model(model: str | None) -> JudgeModel | None:
    if not model:
        return None
    from llm.langchain_model import build_chat_model

    return LangChainJudgeModel(build_chat_model(model))
