"""Ranks context items by relevance to the task, recency and trust."""

from collections.abc import Sequence

from context_engine.context_schemas import ContextItem
from memory.similarity import relevance_to, tokens

_RELEVANCE_WEIGHT = 0.5
_RECENCY_WEIGHT = 0.3
_TRUST_WEIGHT = 0.2
_UNVALIDATED_TRUST = 0.5


class ContextRanker:
    def rank(self, items: Sequence[ContextItem], *, task: str) -> list[ContextItem]:
        task_tokens = tokens(task)
        timestamps = sorted({i.timestamp for i in items if i.timestamp is not None})
        position = {ts: idx / max(1, len(timestamps) - 1) for idx, ts in enumerate(timestamps)}

        def recency(item: ContextItem) -> float:
            return 0.5 if item.timestamp is None else position[item.timestamp]

        ranked = [
            item.model_copy(
                update={
                    "score": round(
                        _RELEVANCE_WEIGHT * relevance_to(task_tokens, item.text)
                        + _RECENCY_WEIGHT * recency(item)
                        + _TRUST_WEIGHT * (1.0 if item.validated else _UNVALIDATED_TRUST),
                        6,
                    )
                }
            )
            for item in items
        ]
        return sorted(ranked, key=lambda i: (-i.score, i.kind, i.ref_id))
