"""Composition helper used by `incident-agents/scripts/*`: the runtime sink over the default store."""

from bootstrap import Platform

from incident_eval.config import EvalSettings
from incident_eval.context.store import SnapshotStore
from incident_eval.events.outbox import FileEventOutbox
from incident_eval.runtime.sink import RuntimeEvaluationSink


def build_runtime_sink(platform: Platform, settings: EvalSettings | None = None) -> RuntimeEvaluationSink:
    settings = settings or EvalSettings.from_env()
    return RuntimeEvaluationSink(platform, SnapshotStore(settings.store_dir), FileEventOutbox(settings.store_dir))
