"""Live mode: playback timing, metrics endpoint, Elasticsearch sink, and the Prometheus alert rules.

No real Prometheus or Elasticsearch needed: the clock is faked and Elasticsearch is a local stub server.
"""

import io
import json
import re
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

from simulator.configs import SystemConfigs
from simulator.live import ElasticsearchSink, MetricsRegistry, run_live, serve_metrics
from simulator.scenarios.base import metric_catalog

ROOT = Path(__file__).resolve().parent.parent
RULES = ROOT.parent / "infra" / "prometheus" / "alert_rules.yml"
START = 1_796_724_000.0  # 2026-12-08T10:00:00Z


def ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


class FakeClock:
    def __init__(self, now: float):
        self.now = now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class RecordingRegistry(MetricsRegistry):
    """Keeps a (time, values) snapshot of every update."""

    def __init__(self, clock: FakeClock):
        super().__init__()
        self.clock = clock
        self.snapshots: list[tuple[float, dict]] = []

    def set(self, specs, values):
        super().set(specs, values)
        self.snapshots.append((self.clock.now, dict(values)))


class RecordingSink:
    def __init__(self, clock: FakeClock):
        self.clock = clock
        self.batches: list[tuple[float, list[dict]]] = []

    def send(self, records):
        self.batches.append((self.clock.now, list(records)))

    @property
    def records(self):
        return [r for _, batch in self.batches for r in batch]


def play(scenarios, cycles, healthy_s=60, incident_s=30, step_s=5):
    clock = FakeClock(START)
    registry, sink = RecordingRegistry(clock), RecordingSink(clock)
    with tempfile.TemporaryDirectory() as tmp:
        incidents = Path(tmp) / "incidents.ndjson"
        n = run_live(scenarios, SystemConfigs.load(ROOT / "configs"), healthy_s=healthy_s, incident_s=incident_s,
                     step_s=step_s, seed=42, registry=registry, sink=sink, incidents_path=incidents, cycles=cycles,
                     clock=clock.time, sleep=clock.sleep, out=io.StringIO())
        lines = [json.loads(line) for line in incidents.read_text().splitlines()]
    return n, registry, sink, lines


def db_alert(v):
    return v["db_pool_utilization_percent"] >= 80 and v["db_pool_pending_requests"] > 0


def redis_alert(v):
    return v["redis_memory_utilization_percent"] >= 95


class LivePlaybackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # db, redis, db, redis: 90s cycles of 60s healthy + 30s incident
        cls.n, cls.registry, cls.sink, cls.incidents = play(["db-pool-exhaustion", "redis-memory-exhaustion"], 4)

    def test_cycles_alternate_healthy_and_incident_on_schedule(self):
        self.assertEqual(self.n, 4)
        self.assertEqual([i["scenario"] for i in self.incidents],
                         ["db-pool-exhaustion", "redis-memory-exhaustion"] * 2)
        for k, inc in enumerate(self.incidents):
            self.assertEqual(ts(inc["healthy_start"]), START + 90 * k)
            self.assertEqual(ts(inc["incident_start"]), START + 90 * k + 60)
            self.assertEqual(ts(inc["incident_end"]), START + 90 * (k + 1))
            self.assertEqual(inc["ground_truth"]["trigger"]["time"], inc["incident_start"])

    def test_metrics_published_in_real_time_every_step(self):
        times = [t for t, _ in self.registry.snapshots]
        self.assertEqual(times, [START + 5 * i for i in range(4 * 18)])

    def test_alert_conditions_hold_only_during_matching_incident(self):
        for inc in self.incidents:
            lo, hi = ts(inc["incident_start"]), ts(inc["incident_end"])
            for t, v in self.registry.snapshots:
                in_incident = lo <= t < hi
                with self.subTest(scenario=inc["scenario"], t=t):
                    if inc["scenario"] == "db-pool-exhaustion" and in_incident:
                        self.assertTrue(db_alert(v), v)
                        self.assertFalse(redis_alert(v), v)
                    elif inc["scenario"] == "redis-memory-exhaustion" and in_incident:
                        self.assertTrue(redis_alert(v), v)
                        self.assertFalse(db_alert(v), v)
        incident_windows = [(ts(i["incident_start"]), ts(i["incident_end"])) for i in self.incidents]
        for t, v in self.registry.snapshots:
            if not any(lo <= t < hi for lo, hi in incident_windows):
                self.assertFalse(db_alert(v) or redis_alert(v), (t, v))

    def test_counter_stays_monotonic_across_cycles(self):
        evicted = [v["redis_evicted_keys_total"] for _, v in self.registry.snapshots]
        self.assertEqual(evicted, sorted(evicted))
        self.assertEqual(evicted[-1], 50000)  # two redis incidents of 25000 each

    def test_logs_sent_once_and_never_before_their_timestamp(self):
        records = self.sink.records
        self.assertEqual(len({json.dumps(r, sort_keys=True) for r in records}), len(records))
        for sent_at, batch in self.sink.batches:
            for r in batch:
                self.assertLessEqual(ts(r["timestamp"]), sent_at)
        self.assertGreaterEqual(ts(records[-1]["timestamp"]), START + 4 * 90 - 5)

    def test_error_logs_only_during_incidents(self):
        windows = [(ts(i["incident_start"]), ts(i["incident_end"]), i["scenario"]) for i in self.incidents]

        def scenario_at(t):
            return next((s for lo, hi, s in windows if lo <= t < hi), None)

        for r in self.sink.records:
            if r.get("exception") == "ConnectionPoolExhausted":
                self.assertEqual(scenario_at(ts(r["timestamp"])), "db-pool-exhaustion", r)
            if r.get("error") == "OOM command not allowed":
                self.assertEqual(scenario_at(ts(r["timestamp"])), "redis-memory-exhaustion", r)
        self.assertTrue(any(r.get("exception") == "ConnectionPoolExhausted" for r in self.sink.records))
        self.assertTrue(any(r.get("error") == "OOM command not allowed" for r in self.sink.records))

    def test_rejects_incident_shorter_than_a_step(self):
        with self.assertRaises(ValueError):
            play(["db-pool-exhaustion"], 1, incident_s=3, step_s=5)


class MetricsEndpointTest(unittest.TestCase):
    def test_serves_current_values_in_prometheus_text_format(self):
        specs = metric_catalog(SystemConfigs.load(ROOT / "configs"), {})
        registry = MetricsRegistry()
        registry.set(specs, {s.name: 1.5 for s in specs} | {"redis_evicted_keys_total": 7.0})
        server = serve_metrics(registry, "127.0.0.1", 0)
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/metrics"
            with urllib.request.urlopen(url, timeout=5) as resp:
                self.assertIn("text/plain; version=0.0.4", resp.headers["Content-Type"])
                body = resp.read().decode()
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn("# TYPE redis_evicted_keys_total counter\n", body)
        self.assertIn('redis_evicted_keys_total{instance="redis:9121",job="redis-exporter",service="redis"} 7\n',
                      body)
        samples = [line for line in body.splitlines() if not line.startswith("#")]
        self.assertEqual(len(samples), len(specs))
        for line in samples:
            self.assertRegex(line, r'^[a-z0-9_]+\{[^}]+\} [0-9.]+$')  # no timestamp: Prometheus uses scrape time


class StubElasticsearch:
    def __init__(self):
        self.requests: list[tuple[str, str, str]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                stub.requests.append((self.command, self.path, body))
                resp = json.dumps({"acknowledged": True} if self.command == "PUT" else {"errors": False, "items": []})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(resp.encode())

            do_PUT = do_POST = _handle

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class ElasticsearchSinkTest(unittest.TestCase):
    def test_installs_template_then_bulk_indexes(self):
        es = StubElasticsearch()
        try:
            sink = ElasticsearchSink(es.url, "logs-payments-live")
            sink.send([{"timestamp": "2026-12-08T10:00:00.000Z", "level": "INFO"}])
            sink.send([{"timestamp": "2026-12-08T10:00:05.000Z", "level": "ERROR"}])
        finally:
            es.stop()
        self.assertEqual([(m, p) for m, p, _ in es.requests],
                         [("PUT", "/_index_template/incident-simulator-logs"), ("POST", "/_bulk"),
                          ("POST", "/_bulk")])
        template = json.loads(es.requests[0][2])
        self.assertEqual(template["index_patterns"], ["logs-payments-*"])
        self.assertGreater(template["priority"], 100)  # must beat the built-in logs-*-* data stream template
        lines = es.requests[1][2].splitlines()
        self.assertEqual(json.loads(lines[0]), {"index": {"_index": "logs-payments-live"}})
        self.assertEqual(json.loads(lines[1])["level"], "INFO")

    def test_buffers_while_unreachable_and_resends(self):
        es = StubElasticsearch()
        url = es.url
        es.stop()
        err = io.StringIO()
        sink = ElasticsearchSink(url, "logs-payments-live", timeout=1, err=err)
        sink.send([{"n": 1}])
        sink.send([{"n": 2}])
        self.assertEqual(err.getvalue().count("unavailable"), 1)

        es2 = StubElasticsearch()
        try:
            sink.url = es2.url
            sink.send([{"n": 3}])
        finally:
            es2.stop()
        bulk = es2.requests[-1][2].splitlines()
        self.assertEqual([json.loads(line)["n"] for line in bulk[1::2]], [1, 2, 3])
        self.assertIn("reachable again", err.getvalue())


class AlertRulesTest(unittest.TestCase):
    def test_rules_cover_both_scenarios_and_use_real_metrics(self):
        groups = yaml.safe_load(RULES.read_text(encoding="utf-8"))["groups"]
        rules = {r["alert"]: r for g in groups for r in g["rules"]}
        self.assertEqual(set(rules), {"DbConnectionPoolExhausted", "RedisMemoryExhausted"})
        known = {s.name for s in metric_catalog(SystemConfigs.load(ROOT / "configs"), {})}
        for name, rule in rules.items():
            with self.subTest(alert=name):
                used = set(re.findall(r"[a-z_]+_(?:percent|requests|total|ms|mb)\b", rule["expr"]))
                self.assertTrue(used)
                self.assertLessEqual(used, known)
                self.assertTrue((ROOT.parent / rule["annotations"]["runbook"]).is_file())


if __name__ == "__main__":
    unittest.main()
