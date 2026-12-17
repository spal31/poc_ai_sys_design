"""Deduplicates and fits ranked items into the token budget, preserving provenance."""

from collections.abc import Sequence
from dataclasses import dataclass

from context_engine.context_schemas import ContextItem
from context_engine.token_budget_manager import estimate_tokens

MIN_SHORTENED_CHARS = 120
_ELLIPSIS = "..."


@dataclass(frozen=True)
class CompressionResult:
    items: list[ContextItem]
    truncated: bool
    tokens: int


class ContextCompressor:
    def compress(
        self, ranked: Sequence[ContextItem], *, budget: int, must_keep_kinds: tuple[str, ...]
    ) -> CompressionResult:
        unique = self._dedupe(ranked)
        # Must-keep items are placed first so they claim budget before optional context.
        ordered = [i for i in unique if i.kind in must_keep_kinds] + [
            i for i in unique if i.kind not in must_keep_kinds
        ]
        kept: list[ContextItem] = []
        used = 0
        truncated = False
        for item in ordered:
            cost = estimate_tokens(item.text)
            if used + cost <= budget:
                kept.append(item)
                used += cost
                continue
            truncated = True
            shortened = self._shorten(item, budget - used)
            if shortened is not None:
                kept.append(shortened)
                used += estimate_tokens(shortened.text)
        kept.sort(key=lambda i: (-i.score, i.kind, i.ref_id))
        return CompressionResult(items=kept, truncated=truncated, tokens=used)

    @staticmethod
    def _dedupe(ranked: Sequence[ContextItem]) -> list[ContextItem]:
        seen: set[tuple[str, str]] = set()
        unique: list[ContextItem] = []
        for item in ranked:  # ranked best-first, so the first copy is the best copy
            key = (item.kind, item.ref_id)
            if key not in seen:
                seen.add(key)
                unique.append(item)
        return unique

    @staticmethod
    def _shorten(item: ContextItem, remaining_tokens: int) -> ContextItem | None:
        """Shorten text but keep ref_id and evidence_refs, so provenance survives."""
        max_chars = (remaining_tokens - 1) * 4 - len(_ELLIPSIS)
        if max_chars < MIN_SHORTENED_CHARS:
            return None
        return item.model_copy(update={"text": item.text[:max_chars] + _ELLIPSIS})
