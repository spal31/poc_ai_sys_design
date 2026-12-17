"""LLM abstraction: a narrow `ReasoningModel` protocol and a LangChain implementation."""

from llm.langchain_model import LangChainReasoningModel, build_chat_model
from llm.protocol import (
    ModelOutputError,
    ModelRun,
    ModelTransientError,
    ReasoningModel,
    ToolLike,
)

__all__ = [
    "LangChainReasoningModel",
    "ModelOutputError",
    "ModelRun",
    "ModelTransientError",
    "ReasoningModel",
    "ToolLike",
    "build_chat_model",
]
