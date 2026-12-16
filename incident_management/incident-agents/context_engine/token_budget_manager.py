"""Token budgeting. Counts are estimates; the real tokenizer is model-specific."""

from context_engine.context_schemas import ContextProfile

CHARS_PER_TOKEN = 4


def estimate_tokens(text: str) -> int:
    return len(text) // CHARS_PER_TOKEN + 1


class TokenBudgetManager:
    """Reserves room for instructions and output, then caps context per profile."""

    def __init__(
        self, *, model_window_tokens: int, instruction_reserve: int, output_reserve: int
    ) -> None:
        if model_window_tokens <= instruction_reserve + output_reserve:
            raise ValueError("model window must exceed the instruction and output reserves")
        self._available = model_window_tokens - instruction_reserve - output_reserve

    def context_budget(self, profile: ContextProfile) -> int:
        return min(profile.max_context_tokens, self._available)
