"""Metric definitions and deterministic time-series generation."""

import random
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from simulator.timeline import Timeline

SHAPES: dict[str, Callable[[float], float]] = {
    "linear": lambda p: p,
    "smooth": lambda p: p * p * (3 - 2 * p),   # smoothstep: slow start, fast middle, plateau
    "late": lambda p: p * p,                    # stays low, then accelerates
}

Sample = tuple[datetime, float]


@dataclass(frozen=True)
class MetricSpec:
    name: str
    help: str
    labels: dict[str, str]
    baseline: float
    incident: float
    type: str = "gauge"          # "gauge" or "counter"
    noise: float = 0.03          # relative std-dev of gaussian jitter (gauges only)
    delay: float = 0.0           # fraction of the ramp that passes before this metric moves
    shape: str = "smooth"
    integer: bool = False
    decimals: int = 2
    lo: float = 0.0
    hi: float | None = None
    # Computes the value from the other metrics at the same tick (e.g. a utilization ratio).
    derive: Callable[[dict[str, float]], float] | None = field(default=None, compare=False)

    def __post_init__(self):
        if self.type not in ("gauge", "counter"):
            raise ValueError(f"{self.name}: unknown type {self.type}")
        if self.type == "counter" and not self.name.endswith("_total"):
            raise ValueError(f"{self.name}: counters must end in _total")
        if self.shape not in SHAPES:
            raise ValueError(f"{self.name}: unknown shape {self.shape}")
        if not 0.0 <= self.delay < 1.0:
            raise ValueError(f"{self.name}: delay must be in [0, 1)")


def _progress(spec: MetricSpec, timeline: Timeline, t: datetime) -> float:
    p = timeline.progress(t)
    p = max(0.0, (p - spec.delay) / (1.0 - spec.delay))
    return SHAPES[spec.shape](p)


def _finish(spec: MetricSpec, value: float) -> float:
    value = max(spec.lo, value)
    if spec.hi is not None:
        value = min(spec.hi, value)
    return float(round(value)) if spec.integer else round(value, spec.decimals)


def _gauge(spec: MetricSpec, timeline: Timeline, ticks: list[datetime], rng: random.Random) -> list[float]:
    out = []
    for t in ticks:
        target = spec.baseline + (spec.incident - spec.baseline) * _progress(spec, timeline, t)
        out.append(_finish(spec, target + rng.gauss(0.0, spec.noise * abs(target))))
    return out


def _counter(spec: MetricSpec, timeline: Timeline, ticks: list[datetime], rng: random.Random) -> list[float]:
    """Monotonic counter that rises from `baseline` to exactly `incident` by the last tick.

    Growth starts with the ramp and continues through the incident phase, with jittered increments.
    """
    post = [t for t in ticks if t >= timeline.ramp_start]
    span = (ticks[-1] - timeline.ramp_start).total_seconds() or 1.0
    weights, prev = [], 0.0
    for t in post:
        f = (t - timeline.ramp_start).total_seconds() / span
        f = SHAPES[spec.shape](max(0.0, (f - spec.delay) / (1.0 - spec.delay)))
        weights.append(max(0.0, f - prev) * rng.uniform(0.7, 1.3))
        prev = f
    total = sum(weights) or 1.0
    delta = spec.incident - spec.baseline
    out, acc = [], 0.0
    for t in ticks:
        if t >= timeline.ramp_start:
            acc += weights.pop(0)
        out.append(_finish(spec, spec.baseline + delta * acc / total))
    out[-1] = _finish(spec, spec.incident)
    return out


def generate_series(specs: list[MetricSpec], timeline: Timeline, seed_key: str) -> dict[str, list[Sample]]:
    """Generate every metric over the timeline.

    Each metric gets its own RNG seeded from (seed_key, metric name), so adding or reordering
    metrics never changes the values of the others.
    """
    ticks = timeline.ticks()
    values: dict[str, list[float]] = {}
    for spec in specs:
        if spec.derive is not None:
            continue
        rng = random.Random(f"{seed_key}:{spec.name}")
        gen = _counter if spec.type == "counter" else _gauge
        values[spec.name] = gen(spec, timeline, ticks, rng)
    for spec in specs:
        if spec.derive is None:
            continue
        values[spec.name] = [
            _finish(spec, spec.derive({name: v[i] for name, v in values.items()}))
            for i in range(len(ticks))
        ]
    return {spec.name: list(zip(ticks, values[spec.name])) for spec in specs}
