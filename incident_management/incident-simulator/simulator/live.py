"""Live mode: plays scenarios back in real time, in a repeating healthy -> incident cycle.

Each cycle is `healthy_s` seconds of healthy telemetry followed by `incident_s` seconds of one
scenario's incident. With several scenarios, cycles rotate through them.

A cycle is generated up front with the batch machinery (a Timeline whose baseline is the healthy
period, with no ramp), then played back tick by tick against the wall clock:
- metric values are published on a Prometheus /metrics endpoint (MetricsRegistry + serve_metrics);
- log records are bulk-indexed into Elasticsearch once their timestamp has passed (ElasticsearchSink).

Values are seeded from (seed, scenario, cycle number), so they repeat between runs. Only the
timestamps follow the wall clock.
"""

import json
import random
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Protocol, TextIO

from simulator.configs import SystemConfigs
from simulator.exporters import fmt_labels, fmt_value
from simulator.metrics import MetricSpec, Sample, generate_series
from simulator.scenarios import SCENARIOS
from simulator.scenarios.base import Scenario
from simulator.timeline import Timeline, iso


# --- metrics endpoint ------------------------------------------------------------------------

class MetricsRegistry:
    """Current value of every metric, rendered in the Prometheus text exposition format."""

    def __init__(self):
        self._lock = threading.Lock()
        self._specs: dict[str, MetricSpec] = {}
        self._values: dict[str, float] = {}

    def set(self, specs: list[MetricSpec], values: dict[str, float]) -> None:
        with self._lock:
            for spec in specs:
                self._specs[spec.name] = spec
            self._values.update(values)

    def render(self) -> str:
        with self._lock:
            lines = []
            for name, spec in self._specs.items():
                lines.append(f"# HELP {name} {spec.help}")
                lines.append(f"# TYPE {name} {spec.type}")
                lines.append(f"{name}{fmt_labels(spec.labels)} {fmt_value(self._values[name])}")
            return "\n".join(lines) + "\n" if lines else ""


def serve_metrics(registry: MetricsRegistry, host: str, port: int) -> ThreadingHTTPServer:
    """Serve GET /metrics on a daemon thread. Call .shutdown() on the result to stop it."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] != "/metrics":
                self.send_error(404)
                return
            body = registry.render().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # silence per-scrape access logs
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, name="metrics-http", daemon=True).start()
    return server


# --- Elasticsearch sink ----------------------------------------------------------------------

TEMPLATE_NAME = "incident-simulator-logs"

# Priority 200 beats Elasticsearch's built-in `logs-*-*` template (priority 100), which would
# otherwise turn `logs-payments-*` into a data stream that needs an `@timestamp` field.
INDEX_TEMPLATE = {
    "index_patterns": ["logs-payments-*"],
    "priority": 200,
    "template": {
        "settings": {"number_of_shards": 1, "number_of_replicas": 0},
        "mappings": {
            "properties": {
                "timestamp": {"type": "date"},
                "service": {"type": "keyword"},
                "level": {"type": "keyword"},
                "component": {"type": "keyword"},
                "exception": {"type": "keyword"},
                "error": {"type": "keyword"},
                "message": {"type": "text", "fields": {"keyword": {"type": "keyword", "ignore_above": 256}}},
            }
        },
    },
}


class LogSink(Protocol):
    def send(self, records: list[dict]) -> None: ...


class ElasticsearchSink:
    """Bulk-indexes log records. Buffers them while Elasticsearch is unreachable and retries on the next send."""

    def __init__(self, url: str, index: str, *, timeout: float = 3.0, max_buffer: int = 50_000,
                 err: TextIO = sys.stderr):
        self.url = url.rstrip("/")
        self.index = index
        self.timeout = timeout
        self.max_buffer = max_buffer
        self.err = err
        self._buffer: list[dict] = []
        self._template_ready = False
        self._down = False

    def send(self, records: list[dict]) -> None:
        self._buffer.extend(records)
        if len(self._buffer) > self.max_buffer:
            dropped = len(self._buffer) - self.max_buffer
            del self._buffer[:dropped]
            print(f"warning: Elasticsearch buffer full, dropped the {dropped} oldest log records", file=self.err)
        if not self._buffer:
            return
        try:
            if not self._template_ready:
                self._request("PUT", f"/_index_template/{TEMPLATE_NAME}", json.dumps(INDEX_TEMPLATE),
                              "application/json")
                self._template_ready = True
            action = json.dumps({"index": {"_index": self.index}})
            body = "".join(f"{action}\n{json.dumps(r)}\n" for r in self._buffer)
            resp = self._request("POST", "/_bulk", body, "application/x-ndjson")
        except (urllib.error.URLError, OSError) as e:  # HTTPError is a URLError
            if not self._down:
                print(f"warning: Elasticsearch unavailable at {self.url} ({e}); buffering logs and retrying",
                      file=self.err)
                self._down = True
            return
        if self._down:
            print(f"Elasticsearch reachable again; sent {len(self._buffer)} buffered log records", file=self.err)
            self._down = False
        total = len(self._buffer)
        self._buffer.clear()
        if resp.get("errors"):
            failed = [item for item in resp.get("items", []) if "error" in next(iter(item.values()))]
            reason = next(iter(failed[0].values()))["error"] if failed else "unknown"
            print(f"warning: Elasticsearch rejected {len(failed)} of {total} log records: {reason}", file=self.err)

    def _request(self, method: str, path: str, body: str, content_type: str) -> dict:
        req = urllib.request.Request(self.url + path, data=body.encode("utf-8"), method=method,
                                     headers={"Content-Type": content_type})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read() or b"{}")


class NullSink:
    def send(self, records: list[dict]) -> None:
        pass


# --- playback --------------------------------------------------------------------------------

@dataclass(frozen=True)
class Cycle:
    number: int
    scenario: Scenario
    timeline: Timeline
    specs: list[MetricSpec]
    series: dict[str, list[Sample]]
    logs: list[dict]


def plan_cycle(scenario_name: str, configs: SystemConfigs, *, number: int, start: datetime, healthy_s: int,
               incident_s: int, step_s: int, seed: int) -> Cycle:
    """Generate one healthy -> incident cycle in full, ready to be played back."""
    scenario = SCENARIOS[scenario_name](configs)
    timeline = Timeline(start=start, duration=timedelta(seconds=healthy_s + incident_s),
                        baseline=timedelta(seconds=healthy_s), ramp=timedelta(0), step=timedelta(seconds=step_s))
    specs = scenario.metric_specs()
    key = f"{seed}:{scenario.name}:live:{number}"
    series = generate_series(specs, timeline, seed_key=key)
    logs = scenario.generate_logs(timeline, series, random.Random(f"{key}:logs"))
    return Cycle(number, scenario, timeline, specs, series, logs)


def run_live(scenario_names: list[str], configs: SystemConfigs, *, healthy_s: int, incident_s: int, step_s: int,
             seed: int, registry: MetricsRegistry, sink: LogSink, incidents_path: Path | None = None,
             cycles: int | None = None, clock: Callable[[], float] = time.time,
             sleep: Callable[[float], None] = time.sleep, out: TextIO = sys.stdout) -> int:
    """Play cycles back in real time until `cycles` have run (forever if None) or Ctrl+C.

    Returns the number of cycles started.
    """
    if step_s <= 0:
        raise ValueError("step must be positive")
    if healthy_s < step_s or incident_s < step_s:
        raise ValueError(f"healthy and incident periods must each be at least one step ({step_s}s)")

    def wait_until(t: datetime) -> None:
        delay = t.timestamp() - clock()
        if delay > 0:
            sleep(delay)

    def flush_before(t: datetime) -> None:
        # pending is time-ordered: send everything stamped before t.
        stamp = iso(t, millis=True)
        n = next((i for i, r in enumerate(pending) if r["timestamp"] >= stamp), len(pending))
        if n:
            sink.send(pending[:n])
            del pending[:n]

    start = datetime.fromtimestamp(int(clock()), tz=timezone.utc)
    counter_offsets: dict[str, float] = {}  # keeps counters monotonic across cycles
    pending: list[dict] = []
    number = 0
    try:
        while cycles is None or number < cycles:
            cycle = plan_cycle(scenario_names[number % len(scenario_names)], configs, number=number, start=start,
                               healthy_s=healthy_s, incident_s=incident_s, step_s=step_s, seed=seed)
            number += 1
            tl = cycle.timeline
            print(f"cycle {number}: healthy {tl.start:%H:%M:%S}-{tl.incident_start:%H:%M:%S}, "
                  f"{cycle.scenario.name} {tl.incident_start:%H:%M:%S}-{tl.end:%H:%M:%S} UTC", file=out, flush=True)
            if incidents_path is not None:
                _record_incident(incidents_path, cycle)
            pending.extend(cycle.logs)

            values: dict[str, float] = {}
            for i, t in enumerate(tl.ticks()):
                wait_until(t)
                values = {s.name: cycle.series[s.name][i][1] + counter_offsets.get(s.name, 0.0)
                          for s in cycle.specs}
                registry.set(cycle.specs, values)
                if t == tl.incident_start:
                    print(f"{t:%H:%M:%S} incident started: {cycle.scenario.name}", file=out, flush=True)
                flush_before(t)
            counter_offsets.update({s.name: values[s.name] for s in cycle.specs if s.type == "counter"})
            start = tl.end
        wait_until(start)
        flush_before(start)
    except KeyboardInterrupt:
        flush_before(datetime.fromtimestamp(clock(), tz=timezone.utc))
        print("stopped", file=out, flush=True)
    return number


def _record_incident(path: Path, cycle: Cycle) -> None:
    """Append the cycle's answer key for eval. Never send this to Elasticsearch or the agents."""
    tl = cycle.timeline
    record = {
        "cycle": cycle.number + 1,
        "scenario": cycle.scenario.name,
        "healthy_start": iso(tl.start),
        "incident_start": iso(tl.incident_start),
        "incident_end": iso(tl.end),
        "ground_truth": cycle.scenario.ground_truth(tl),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(record) + "\n")
