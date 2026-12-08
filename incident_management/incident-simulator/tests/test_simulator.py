"""Verifies generated artifacts against the scenario spec.

Run from incident-simulator/:  python -m unittest -v
(also runs under pytest:       python -m pytest tests)
"""

import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path

from simulator import config
from simulator.cli import main
from simulator.configs import SystemConfigs, lookup
from simulator.runner import build_timeline, run
from simulator.scenarios import SCENARIOS

ROOT = Path(__file__).resolve().parent.parent

# metric -> (baseline, incident) from the scenario spec
SPEC = {
    "db-pool-exhaustion": {
        "api_p95_latency_ms": (200, 3500),
        "http_5xx_rate_percent": (0.1, 18.0),
        "db_pool_utilization_percent": (40, 100),
        "db_active_connections": (4, 10),
        "db_cpu_utilization_percent": (25, 85),
    },
    "redis-memory-exhaustion": {
        "redis_memory_used_mb": (200, 512),
        "redis_memory_utilization_percent": (39, 100),
        "redis_cache_hit_ratio_percent": (95, 65),
        "redis_latency_ms": (2, 80),
        "api_p95_latency_ms": (180, 900),
    },
}

DB_ERROR_KEYS = ["timestamp", "service", "level", "exception", "message", "timeout_ms", "pool_size",
                 "active_connections"]
REDIS_WARN_KEYS = ["timestamp", "service", "level", "component", "message", "error", "operation", "key"]


def ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def generate(out: Path, scenario: str, seed: int = config.SEED) -> dict:
    cls = SCENARIOS[scenario]
    timeline = build_timeline(cls, start=None, duration_min=60, baseline_min=None, ramp_min=None, step_s=15)
    return run(scenario, configs=SystemConfigs.load(ROOT / "configs"), timeline=timeline, seed=seed,
               output_dir=out)


class ScenarioArtifactsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls._tmp.name)
        cls.manifests = {name: generate(cls.out, name) for name in SCENARIOS}

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def load(self, scenario):
        d = self.out / scenario
        metrics = {r["metric"]["__name__"]: [(t, float(v)) for t, v in r["values"]]
                   for r in json.loads((d / "metrics.json").read_text())["data"]["result"]}
        logs = [json.loads(line) for line in (d / "logs.ndjson").read_text().splitlines()]
        return self.manifests[scenario]["timeline"], metrics, logs

    def test_metric_progression_matches_spec(self):
        for scenario, targets in SPEC.items():
            tl, metrics, _ = self.load(scenario)
            ramp, incident = ts(tl["ramp_start"]), ts(tl["incident_start"])
            for name, (base, peak) in targets.items():
                with self.subTest(scenario=scenario, metric=name):
                    b = [v for t, v in metrics[name] if t < ramp]
                    i = [v for t, v in metrics[name] if t >= incident]
                    self.assertAlmostEqual(sum(b) / len(b), base, delta=max(0.05 * base, 0.05))
                    self.assertAlmostEqual(sum(i) / len(i), peak, delta=0.05 * peak)

    def test_counter_is_monotonic_and_reaches_target(self):
        tl, metrics, _ = self.load("redis-memory-exhaustion")
        values = [v for _, v in metrics["redis_evicted_keys_total"]]
        self.assertEqual(values, sorted(values))
        self.assertEqual(values[-1], 25000)
        self.assertTrue(all(v == 0 for t, v in metrics["redis_evicted_keys_total"] if t < ts(tl["ramp_start"])))

    def test_unaffected_subsystem_stays_healthy(self):
        _, metrics, _ = self.load("db-pool-exhaustion")
        self.assertEqual(max(v for _, v in metrics["redis_evicted_keys_total"]), 0)
        self.assertLess(max(v for _, v in metrics["redis_latency_ms"]), 5)

    def test_values_respect_config_limits(self):
        cfg = SystemConfigs.load(ROOT / "configs")
        pool = lookup(cfg.payment_service, "database.pool.max_connections")
        for scenario in SCENARIOS:
            _, metrics, _ = self.load(scenario)
            self.assertLessEqual(max(v for _, v in metrics["db_active_connections"]), pool)
            self.assertLessEqual(max(v for _, v in metrics["db_pool_utilization_percent"]), 100)
            self.assertLessEqual(max(v for _, v in metrics["redis_memory_utilization_percent"]), 100)

    def test_db_incident_logs_match_schema(self):
        tl, _, logs = self.load("db-pool-exhaustion")
        errors = [r for r in logs if r.get("exception") == "ConnectionPoolExhausted"]
        self.assertGreater(len(errors), 1000)
        for r in errors:
            self.assertEqual(list(r), DB_ERROR_KEYS)
            self.assertEqual((r["service"], r["level"], r["message"]),
                             ("payment-service", "ERROR", "Unable to acquire database connection"))
            self.assertEqual((r["timeout_ms"], r["pool_size"], r["active_connections"]), (3000, 10, 10))
            self.assertGreaterEqual(ts(r["timestamp"]), ts(tl["ramp_start"]))

    def test_redis_incident_logs_match_schema(self):
        tl, _, logs = self.load("redis-memory-exhaustion")
        warns = [r for r in logs if r.get("message") == "Redis cache write failed"]
        self.assertGreater(len(warns), 1000)
        for r in warns:
            self.assertEqual(list(r), REDIS_WARN_KEYS)
            self.assertEqual((r["service"], r["level"], r["component"], r["error"], r["operation"]),
                             ("payment-service", "WARN", "redis-cache", "OOM command not allowed", "SET"))
            self.assertRegex(r["key"], r"^customer:profile:\d+$")
            self.assertGreaterEqual(ts(r["timestamp"]), ts(tl["ramp_start"]))
        self.assertTrue(any(r["level"] == "ERROR" and r.get("error") == "OOM command not allowed" for r in logs))

    def test_baseline_logs_are_healthy(self):
        for scenario in SCENARIOS:
            tl, _, logs = self.load(scenario)
            baseline = [r for r in logs if ts(r["timestamp"]) < ts(tl["ramp_start"])]
            with self.subTest(scenario=scenario):
                self.assertGreater(len(baseline), 500)
                self.assertGreater(sum(r["level"] == "INFO" for r in baseline) / len(baseline), 0.95)
                self.assertFalse(any(r.get("exception") == "ConnectionPoolExhausted" or "error" in r
                                     for r in baseline))

    def test_logs_are_time_ordered_within_window(self):
        for scenario in SCENARIOS:
            tl, _, logs = self.load(scenario)
            times = [ts(r["timestamp"]) for r in logs]
            self.assertEqual(times, sorted(times))
            self.assertGreaterEqual(times[0], ts(tl["start"]))
            self.assertLess(times[-1], ts(tl["end"]))
            for r in logs:
                self.assertRegex(r["timestamp"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")

    def test_openmetrics_format(self):
        for scenario in SCENARIOS:
            lines = (self.out / scenario / "metrics.prom").read_text().splitlines()
            self.assertEqual(lines[-1], "# EOF")
            seen_families, current, last_ts = set(), None, {}
            for line in lines[:-1]:
                if line.startswith("# TYPE "):
                    _, _, family, kind = line.split()
                    self.assertNotIn(family, seen_families, "metric families must be contiguous")
                    seen_families.add(family)
                    current = family
                    continue
                if line.startswith("#"):
                    continue
                m = re.fullmatch(r"([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\}) (\S+) (\d+)", line)
                self.assertIsNotNone(m, line)
                name, labels, _, t = m.groups()
                self.assertTrue(name.startswith(current), line)
                self.assertGreater(int(t), last_ts.get(name + labels, -1))
                last_ts[name + labels] = int(t)

    def test_ground_truth_points_at_real_config_and_runbooks(self):
        cfg = SystemConfigs.load(ROOT / "configs")
        files = {"configs/payment-service.yaml": cfg.payment_service, "configs/redis.yaml": cfg.redis,
                 "configs/postgres.yaml": cfg.postgres}
        for scenario in SCENARIOS:
            gt = json.loads((self.out / scenario / "ground_truth.json").read_text())
            for fix in gt["expected_remediation"]:
                with self.subTest(scenario=scenario, key=fix["key"]):
                    self.assertEqual(lookup(files[fix["file"]], fix["key"]), fix["current"])
            for rb in gt["expected_runbooks"]:
                self.assertTrue((ROOT / "runbooks" / f"{rb}.md").is_file(), rb)


class DeterminismTest(unittest.TestCase):
    def test_same_seed_is_byte_identical_and_seed_matters(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b, \
                tempfile.TemporaryDirectory() as c:
            for scenario in SCENARIOS:
                generate(Path(a), scenario, seed=7)
                generate(Path(b), scenario, seed=7)
                generate(Path(c), scenario, seed=8)
                for f in ("metrics.prom", "metrics.json", "logs.ndjson", "manifest.json"):
                    with self.subTest(scenario=scenario, file=f):
                        self.assertEqual((Path(a) / scenario / f).read_bytes(), (Path(b) / scenario / f).read_bytes())
                self.assertNotEqual((Path(a) / scenario / "logs.ndjson").read_bytes(),
                                    (Path(c) / scenario / "logs.ndjson").read_bytes())


class CliTest(unittest.TestCase):
    def test_rejects_timeline_without_incident_phase(self):
        err = io.StringIO()
        with redirect_stderr(err):
            code = main(["--scenario", "db-pool-exhaustion", "--duration", "20", "--output-dir", tempfile.gettempdir()])
        self.assertEqual(code, 2)
        self.assertIn("baseline + ramp", err.getvalue())

    def test_custom_timeline(self):
        with tempfile.TemporaryDirectory() as d, redirect_stdout(io.StringIO()):
            code = main(["--scenario", "redis-memory-exhaustion", "--duration", "30", "--baseline", "10",
                         "--ramp", "5", "--step", "30", "--start", "2026-01-01T00:00:00Z", "--output-dir", d,
                         "--metrics-format", "json"])
            self.assertEqual(code, 0)
            m = json.loads((Path(d) / "redis-memory-exhaustion" / "manifest.json").read_text())
            self.assertEqual(m["timeline"]["incident_start"], "2026-01-01T00:15:00Z")
            self.assertFalse((Path(d) / "redis-memory-exhaustion" / "metrics.prom").exists())


class RunbooksTest(unittest.TestCase):
    SECTIONS = ["## Symptoms", "## Diagnostic Queries", "## Root Causes", "## Remediation Steps"]

    def test_at_least_15_structured_runbooks(self):
        runbooks = [p for p in (ROOT / "runbooks").glob("*.md") if p.name != "README.md"]
        self.assertGreaterEqual(len(runbooks), 15)
        for p in runbooks:
            text = p.read_text(encoding="utf-8")
            with self.subTest(runbook=p.name):
                positions = [text.find(s) for s in self.SECTIONS]
                self.assertTrue(all(pos >= 0 for pos in positions), positions)
                self.assertEqual(positions, sorted(positions))


if __name__ == "__main__":
    unittest.main()
