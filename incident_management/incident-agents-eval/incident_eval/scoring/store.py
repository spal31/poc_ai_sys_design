"""Durable evaluation results and publication state (HLD 12.1, 20.1).

Key = execution_id + stage + evaluator + evaluator version, so a redelivered event cannot create a second
result. A result is persisted *before* it is published; a failed publication stays `pending` and is retried
later, so a Langfuse outage loses nothing and never touches the incident workflow."""

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from incident_eval.schemas import EvaluationContext, EvaluationResult


def result_key(context: EvaluationContext, result: EvaluationResult) -> str:
    raw = "|".join([context.execution_id or context.incident_id, context.stage,
                    result.evaluator_name, result.evaluator_version])
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


class ResultStore:
    def __init__(self, root: Path) -> None:
        self._dir = root / "results"

    def _path(self, key: str) -> Path:
        return self._dir / f"{key}.json"

    def get(self, key: str) -> dict[str, Any] | None:
        try:
            return json.loads(self._path(key).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def put(self, key: str, record: dict[str, Any]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._dir, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, default=str)
        os.replace(tmp, self._path(key))  # atomic: a crash never leaves a half-written record

    def all(self) -> list[dict[str, Any]]:
        if not self._dir.exists():
            return []
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(self._dir.glob("*.json"))]
