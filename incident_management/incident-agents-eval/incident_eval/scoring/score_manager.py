"""The only component that publishes scores (HLD section 12)."""

import logging
from typing import Any, Protocol

from guardrails.redaction import redact_value

from incident_eval.scoring.store import ResultStore, result_key
from incident_eval.schemas import EvaluationContext, EvaluationResult

logger = logging.getLogger(__name__)


class ScorePublisher(Protocol):
    def publish(self, *, trace_id: str, score_id: str, result: EvaluationResult) -> None:
        """Raise on failure: the manager keeps the result pending and retries."""
        ...

    def flush(self) -> None: ...


class LangfuseScorePublisher:
    """Numeric scores on the trace. Booleans are always 1.0/0.0 so one score name has one representation."""

    def __init__(self, client: Any) -> None:  # noqa: ANN401
        self._client = client

    def publish(self, *, trace_id: str, score_id: str, result: EvaluationResult) -> None:
        self._client.create_score(
            trace_id=trace_id, score_id=score_id, name=result.score_name, value=float(result.value)
            if not isinstance(result.value, str) else result.value,
            data_type=result.data_type, comment=result.comment[:500],
            metadata={"evaluator": result.evaluator_name, "evaluator_version": result.evaluator_version,
                      "verdict": result.verdict, **redact_value(result.metadata)},
        )

    def flush(self) -> None:
        self._client.flush()


def build_langfuse_publisher() -> LangfuseScorePublisher | None:
    try:
        from langfuse import Langfuse

        return LangfuseScorePublisher(Langfuse())
    except Exception:  # noqa: BLE001 - missing SDK or bad credentials: scores stay local
        logger.warning("langfuse_unavailable reason=client_init_failed")
        return None


class ScoreManager:
    def __init__(self, store: ResultStore, publisher: ScorePublisher | None = None) -> None:
        self._store = store
        self._publisher = publisher

    def record(self, context: EvaluationContext, results: list[EvaluationResult]) -> list[str]:
        """Persist every result once, then publish. Returns the keys written by this call."""
        written = []
        for result in results:
            key = result_key(context, result)
            existing = self._store.get(key)
            if existing is not None and existing["publication"] in ("published", "local_only"):
                continue  # duplicate delivery
            if existing is None:
                self._store.put(key, {
                    "key": key, "incident_id": context.incident_id, "execution_id": context.execution_id,
                    "trace_id": context.trace_id, "stage": context.stage,
                    "result": result.model_dump(mode="json"),
                    "publication": "pending" if context.trace_id and self._publisher else "local_only",
                    "attempts": 0,
                })
                written.append(key)
        self.publish_pending()
        return written

    def publish_pending(self) -> int:
        """Publish stored results that are still pending. Failures stay pending; never raises."""
        if self._publisher is None:
            return 0
        sent = 0
        for record in self._store.all():
            if record["publication"] != "pending":
                continue
            try:
                self._publisher.publish(trace_id=record["trace_id"], score_id=record["key"],
                                        result=EvaluationResult.model_validate(record["result"]))
            except Exception as err:  # noqa: BLE001 - Langfuse outage must not fail evaluation
                record["attempts"] += 1
                logger.warning("score_publish_failed key=%s error=%s", record["key"], type(err).__name__)
            else:
                record["publication"] = "published"
                sent += 1
            self._store.put(record["key"], record)
        if sent:
            try:
                self._publisher.flush()
            except Exception as err:  # noqa: BLE001
                logger.warning("score_flush_failed error=%s", type(err).__name__)
        return sent
