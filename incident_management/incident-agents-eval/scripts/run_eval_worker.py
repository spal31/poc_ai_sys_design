"""Runtime evaluation: relay the outbox to Kafka, and run the worker that scores stage snapshots.

Run from incident-agents-eval/:
  python scripts/run_eval_worker.py worker --source directory   # evaluate pending outbox events, no Kafka
  python scripts/run_eval_worker.py relay                       # publish pending outbox events to Kafka
  python scripts/run_eval_worker.py worker --source kafka       # consume the evaluation topic
  python scripts/run_eval_worker.py retry-scores                # re-publish scores that failed to reach Langfuse

Add --judge to also run LLM judges (EVAL_JUDGE_MODEL). Stop with Ctrl+C.
"""

import argparse
import logging
import signal

from _common import load_env

load_env()

from incident_eval.config import EvalSettings  # noqa: E402
from incident_eval.context import SnapshotStore  # noqa: E402
from incident_eval.dispatcher import EvaluationDispatcher, default_deterministic, default_judges  # noqa: E402
from incident_eval.events import FileEventOutbox, relay_pending  # noqa: E402
from incident_eval.judges import build_judge_model  # noqa: E402
from incident_eval.runtime import DirectoryEventSource, EvaluationWorker  # noqa: E402
from incident_eval.scoring import ResultStore, ScoreManager, build_langfuse_publisher  # noqa: E402


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("worker", "relay", "retry-scores"))
    parser.add_argument("--source", choices=("directory", "kafka"), default="directory")
    parser.add_argument("--judge", action="store_true")
    parser.add_argument("--once", action="store_true", help="exit when the source is empty")
    args = parser.parse_args()
    settings = EvalSettings.from_env()
    outbox = FileEventOutbox(settings.store_dir)

    if args.command == "relay":
        from incident_eval.events.kafka import KafkaEventPublisher

        publisher = KafkaEventPublisher(settings)
        try:
            sent = relay_pending(outbox, publisher, on_error=lambda eid, err: logging.error(
                "relay_failed event=%s error=%s", eid, type(err).__name__))
        finally:
            publisher.close()
        print(f"relayed {sent} event(s) to {settings.evaluation_topic}")
        return 0

    publisher = build_langfuse_publisher() if settings.should_publish_scores else None
    scores = ScoreManager(ResultStore(settings.store_dir), publisher)
    if args.command == "retry-scores":
        print(f"published {scores.publish_pending()} pending score(s)")
        return 0

    judges = default_judges(build_judge_model(settings.judge_model) if args.judge else None,
                            max_input_chars=settings.judge_max_input_chars, pass_score=settings.judge_pass_score,
                            fail_score=settings.judge_fail_score)
    dispatcher = EvaluationDispatcher(default_deterministic(), judges,
                                      judge_timeout_seconds=settings.judge_timeout_seconds,
                                      judge_max_attempts=settings.judge_max_attempts)
    worker = EvaluationWorker(SnapshotStore(settings.store_dir), dispatcher, scores, settings.store_dir,
                              max_attempts=settings.worker_max_attempts, backoff_seconds=settings.worker_backoff_seconds)
    if args.source == "kafka":
        from incident_eval.events.kafka import KafkaEventSource

        source = KafkaEventSource(settings)
    else:
        source = DirectoryEventSource(outbox)

    stopping = False

    def stop(*_: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    handled = worker.run(source, should_stop=lambda: stopping, idle_exit=args.once or args.source == "directory")
    scores.publish_pending()
    if publisher is not None:
        publisher.flush()
    print(f"handled {handled} event(s); results in {settings.store_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
