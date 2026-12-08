"""Writers for metric (OpenMetrics text, Prometheus JSON matrix) and log (NDJSON) artifacts."""

import json
from pathlib import Path

from simulator.metrics import MetricSpec, Sample


def fmt_value(value: float) -> str:
    return str(int(value)) if value == int(value) else repr(value)


def fmt_labels(labels: dict[str, str]) -> str:
    body = ",".join(f'{k}="{v}"' for k, v in sorted(labels.items()))
    return "{" + body + "}" if body else ""


def write_openmetrics(path: Path, specs: list[MetricSpec], series: dict[str, list[Sample]]) -> None:
    """OpenMetrics text with explicit timestamps (seconds).

    Backfill into Prometheus with: promtool tsdb create-blocks-from openmetrics metrics.prom <data-dir>
    """
    lines = []
    for spec in specs:
        family = spec.name.removesuffix("_total") if spec.type == "counter" else spec.name
        lines.append(f"# HELP {family} {spec.help}")
        lines.append(f"# TYPE {family} {spec.type}")
        labels = fmt_labels(spec.labels)
        for t, v in series[spec.name]:
            lines.append(f"{spec.name}{labels} {fmt_value(v)} {int(t.timestamp())}")
    lines.append("# EOF")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def write_prometheus_json(path: Path, specs: list[MetricSpec], series: dict[str, list[Sample]]) -> None:
    """Same shape as a Prometheus /api/v1/query_range response (resultType: matrix)."""
    result = [
        {
            "metric": {"__name__": spec.name, **spec.labels},
            "type": spec.type,
            "help": spec.help,
            "values": [[int(t.timestamp()), fmt_value(v)] for t, v in series[spec.name]],
        }
        for spec in specs
    ]
    write_json(path, {"status": "success", "data": {"resultType": "matrix", "result": result}})


def write_ndjson(path: Path, records: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for r in records:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")


def write_json(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8", newline="\n")
