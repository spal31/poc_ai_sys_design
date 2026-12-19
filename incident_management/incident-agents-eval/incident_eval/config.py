"""Single place that reads environment variables for incident-agents-eval (`EVAL_*`).

Langfuse credentials are read by the Langfuse SDK from `LANGFUSE_*`; only their presence is checked here.
Nothing in this module logs or stores a secret.
"""

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from incident_eval.paths import EVAL_ROOT


def _flag(name: str, default: str) -> str:
    return os.environ.get(name, default).strip().lower()


class EvalSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    store_dir: Path = EVAL_ROOT / ".eval-data"
    """Snapshots, outbox, results and dead letters. Gitignored."""
    dataset_path: Path = EVAL_ROOT / "datasets" / "incidents_v1.jsonl"
    dataset_name: str = "incident_management_regression_v1"

    kafka_bootstrap_servers: str = "localhost:9092"
    evaluation_topic: str = "incident-evaluation-events"
    evaluation_group_id: str = "incident-evaluation-group"

    judge_model: str | None = None
    """`provider:model` for the LLM judges. Unset: only deterministic evaluators run."""
    judge_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    judge_max_attempts: int = Field(default=2, ge=1, le=5)
    judge_max_input_chars: int = Field(default=8000, ge=1000, le=60000)
    judge_pass_score: float = Field(default=0.7, ge=0, le=1)
    judge_fail_score: float = Field(default=0.4, ge=0, le=1)

    publish_scores: Literal["auto", "true", "false"] = "auto"
    """auto: publish to Langfuse only when LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set."""

    worker_max_attempts: int = Field(default=3, ge=1, le=10)
    worker_backoff_seconds: float = Field(default=1.0, ge=0, le=60)

    gate_min_rca_accuracy: float = Field(default=0.85, ge=0, le=1)
    gate_min_remedy_completeness: float = Field(default=0.95, ge=0, le=1)
    gate_min_evidence_coverage: float = Field(default=0.90, ge=0, le=1)
    gate_min_recovery_success: float = Field(default=0.90, ge=0, le=1)

    @property
    def should_publish_scores(self) -> bool:
        if self.publish_scores != "auto":
            return self.publish_scores == "true"
        return bool(os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"))

    @classmethod
    def from_env(cls) -> "EvalSettings":
        env = os.environ.get
        values: dict[str, object] = {}

        def put(field: str, name: str, cast: type = str) -> None:
            raw = env(f"EVAL_{name}")
            if raw not in (None, ""):
                values[field] = cast(raw)

        put("store_dir", "STORE_DIR", Path)
        put("dataset_path", "DATASET_PATH", Path)
        put("dataset_name", "DATASET_NAME")
        put("kafka_bootstrap_servers", "KAFKA_BOOTSTRAP_SERVERS")
        put("evaluation_topic", "TOPIC")
        put("evaluation_group_id", "GROUP_ID")
        put("judge_model", "JUDGE_MODEL")
        put("judge_timeout_seconds", "JUDGE_TIMEOUT_SECONDS", float)
        put("judge_max_attempts", "JUDGE_MAX_ATTEMPTS", int)
        put("judge_max_input_chars", "JUDGE_MAX_INPUT_CHARS", int)
        put("judge_pass_score", "JUDGE_PASS_SCORE", float)
        put("judge_fail_score", "JUDGE_FAIL_SCORE", float)
        raw_publish = _flag("EVAL_PUBLISH_SCORES", "auto")
        values["publish_scores"] = raw_publish
        put("worker_max_attempts", "WORKER_MAX_ATTEMPTS", int)
        put("worker_backoff_seconds", "WORKER_BACKOFF_SECONDS", float)
        put("gate_min_rca_accuracy", "GATE_MIN_RCA_ACCURACY", float)
        put("gate_min_remedy_completeness", "GATE_MIN_REMEDY_COMPLETENESS", float)
        put("gate_min_evidence_coverage", "GATE_MIN_EVIDENCE_COVERAGE", float)
        put("gate_min_recovery_success", "GATE_MIN_RECOVERY_SUCCESS", float)
        return cls.model_validate(values)
