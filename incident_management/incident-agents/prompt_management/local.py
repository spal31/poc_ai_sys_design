"""Local prompts: the repository defaults, used when Langfuse prompts are not configured."""

from prompt_management.types import ResolvedPrompt


class LocalPromptProvider:
    def __init__(self, version: str) -> None:
        self._version = version

    def get(self, name: str, fallback: str) -> ResolvedPrompt:
        return ResolvedPrompt(name=name, text=fallback, version=self._version, source="local")
