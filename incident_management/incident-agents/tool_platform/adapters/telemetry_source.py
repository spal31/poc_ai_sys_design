"""Maps incidents to simulator telemetry files. Only fixed, non-answer-key files are readable."""

from collections.abc import Mapping
from pathlib import Path

from tool_platform.gateway.errors import TelemetryUnavailableError

_METRICS_FILE = "metrics.json"
_LOGS_FILE = "logs.ndjson"


class TelemetryCatalog:
    """Built at trusted startup. Agents choose an incident, never a path.

    Only `metrics.json` and `logs.ndjson` are ever opened. `ground_truth.json`
    sits in the same directory and is the eval answer key; it is unreachable
    because no code path here builds any other filename.
    """

    def __init__(self, scenario_dirs: Mapping[str, Path]) -> None:
        self._dirs = {incident: path.resolve() for incident, path in scenario_dirs.items()}

    def register(self, incident_id: str, directory: Path) -> None:
        """Trusted startup/intake code only: maps a newly ingested incident to its telemetry directory."""
        self._dirs[incident_id] = directory.resolve()

    def metrics_path(self, incident_id: str) -> Path:
        return self._resolve(incident_id, _METRICS_FILE)

    def logs_path(self, incident_id: str) -> Path:
        return self._resolve(incident_id, _LOGS_FILE)

    def _resolve(self, incident_id: str, filename: str) -> Path:
        directory = self._dirs.get(incident_id)
        path = None if directory is None else directory / filename
        # resolve() defeats symlinks (for example metrics.json -> ground_truth.json).
        if path is None or not path.is_file() or path.resolve() != path:
            raise TelemetryUnavailableError("Telemetry is unavailable for this incident.")
        return path
