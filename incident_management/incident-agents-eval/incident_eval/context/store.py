"""Immutable stage snapshots on disk (stand-in for the durable evaluation-context store of HLD 15.2).

Layout: `<root>/snapshots/<incident_id>/<execution_id>/<stage>.v<N>.json`. A version is written once
(`x` mode) and never modified, so the worker evaluates exactly what the workflow emitted. Identifiers are
validated before they touch a path, so an event cannot traverse out of the store."""

import json
import re
from pathlib import Path

from incident_eval.schemas import EvaluationContext

_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_STAGE = re.compile(r"^[a-z][a-z_]{2,63}$")


class SnapshotError(Exception):
    """Unsafe identifier, missing snapshot or a snapshot that does not match its event."""


def safe_name(value: str, *, kind: str = "identifier") -> str:
    if not _SAFE.fullmatch(value) or ".." in value:
        raise SnapshotError(f"invalid {kind}")
    return value.replace(":", "_")


class SnapshotStore:
    def __init__(self, root: Path) -> None:
        self._root = root / "snapshots"

    def _dir(self, incident_id: str, execution_id: str) -> Path:
        return self._root / safe_name(incident_id, kind="incident_id") / safe_name(execution_id, kind="execution_id")

    @staticmethod
    def _stage(stage: str) -> str:
        if not _STAGE.fullmatch(stage):
            raise SnapshotError("invalid stage")
        return stage

    def save(self, context: EvaluationContext) -> int:
        """Write the next version for this stage and return it."""
        directory = self._dir(context.incident_id, context.execution_id)
        directory.mkdir(parents=True, exist_ok=True)
        stage = self._stage(context.stage)
        payload = context.model_dump_json()
        version = len(list(directory.glob(f"{stage}.v*.json"))) + 1
        while True:
            try:
                with (directory / f"{stage}.v{version}.json").open("x", encoding="utf-8") as handle:
                    handle.write(payload)
                return version
            except FileExistsError:
                version += 1

    def load(self, *, incident_id: str, execution_id: str, stage: str, version: int) -> EvaluationContext:
        path = self._dir(incident_id, execution_id) / f"{self._stage(stage)}.v{int(version)}.json"
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError as err:
            raise SnapshotError("snapshot not found") from err
        context = EvaluationContext.model_validate(json.loads(text))
        if (context.incident_id, context.execution_id, context.stage) != (incident_id, execution_id, stage):
            raise SnapshotError("snapshot identity mismatch")
        return context
