"""Runs one scenario end to end and writes its artifacts."""

import random
from collections import Counter
from datetime import timedelta
from pathlib import Path

from simulator import exporters
from simulator.configs import SystemConfigs
from simulator.metrics import generate_series
from simulator.scenarios import SCENARIOS
from simulator.timeline import Timeline, parse_iso

METRICS_FORMATS = ("openmetrics", "json", "both")


def build_timeline(scenario_cls, *, start: str | None, duration_min: int, baseline_min: int | None,
                   ramp_min: int | None, step_s: int) -> Timeline:
    return Timeline(
        start=parse_iso(start or scenario_cls.default_start),
        duration=timedelta(minutes=duration_min),
        baseline=timedelta(minutes=baseline_min if baseline_min is not None else scenario_cls.default_baseline_minutes),
        ramp=timedelta(minutes=ramp_min if ramp_min is not None else scenario_cls.default_ramp_minutes),
        step=timedelta(seconds=step_s),
    )


def run(scenario_name: str, *, configs: SystemConfigs, timeline: Timeline, seed: int, output_dir: Path,
        metrics_format: str = "both") -> dict:
    """Generate artifacts for one scenario into output_dir/<scenario>/ and return its manifest."""
    if metrics_format not in METRICS_FORMATS:
        raise ValueError(f"metrics_format must be one of {METRICS_FORMATS}")
    scenario = SCENARIOS[scenario_name](configs)
    specs = scenario.metric_specs()
    series = generate_series(specs, timeline, seed_key=f"{seed}:{scenario.name}")
    logs = scenario.generate_logs(timeline, series, random.Random(f"{seed}:{scenario.name}:logs"))

    out = output_dir / scenario.name
    out.mkdir(parents=True, exist_ok=True)
    files = {}
    if metrics_format in ("openmetrics", "both"):
        exporters.write_openmetrics(out / "metrics.prom", specs, series)
        files["metrics_openmetrics"] = "metrics.prom"
    if metrics_format in ("json", "both"):
        exporters.write_prometheus_json(out / "metrics.json", specs, series)
        files["metrics_json"] = "metrics.json"
    exporters.write_ndjson(out / "logs.ndjson", logs)
    files["logs"] = "logs.ndjson"
    exporters.write_json(out / "ground_truth.json", scenario.ground_truth(timeline))
    files["ground_truth"] = "ground_truth.json"

    manifest = {
        "scenario": scenario.name,
        "title": scenario.title,
        "alert": scenario.alert,
        "seed": seed,
        "timeline": timeline.to_dict(),
        "files": files,
        "metrics": [{"name": s.name, "type": s.type, "labels": s.labels, "help": s.help} for s in specs],
        "log_counts": dict(sorted(Counter(f"{r['service']}:{r['level']}" for r in logs).items())),
        "context": {
            "topology": "topology/services.yaml",
            "configs": "configs/",
            "runbooks": "runbooks/",
        },
        "note": "ground_truth.json is the answer key for evaluation; do not give it to the agent under test.",
    }
    exporters.write_json(out / "manifest.json", manifest)
    return manifest
