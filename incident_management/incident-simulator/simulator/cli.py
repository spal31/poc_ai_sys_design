"""Command-line entry point: python -m simulator --scenario <name> [options].

Batch mode (default) writes a full timeline to files and exits. --live plays scenarios back in real
time to a Prometheus /metrics endpoint and Elasticsearch, in a repeating healthy -> incident cycle.
"""

import argparse
import sys
from pathlib import Path

from simulator import config
from simulator.configs import SystemConfigs
from simulator.runner import METRICS_FORMATS, build_timeline, run
from simulator.scenarios import SCENARIOS

BATCH_ONLY = ("duration", "baseline", "ramp", "start")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="python -m simulator",
        description="Generate deterministic Prometheus metrics and Elasticsearch logs for incident scenarios.",
    )
    p.add_argument("--scenario", choices=[*SCENARIOS, "all"],
                   help="scenario to generate, or 'all' (in live mode, cycles rotate through all scenarios)")
    p.add_argument("--list", action="store_true", help="list scenarios and their default timelines, then exit")
    p.add_argument("--step", type=int,
                   help=f"seconds between samples (default: {config.STEP_SECONDS} batch, {config.LIVE_STEP_SECONDS} live)")
    p.add_argument("--seed", type=int, default=config.SEED, help="random seed (default: %(default)s)")
    p.add_argument("--output-dir", type=Path, default=config.OUTPUT_DIR, help="output root (default: %(default)s)")
    p.add_argument("--configs-dir", type=Path, default=config.CONFIGS_DIR, help="system configs (default: %(default)s)")

    batch = p.add_argument_group("batch mode")
    batch.add_argument("--duration", type=int, help=f"total minutes (default: {config.DURATION_MINUTES})")
    batch.add_argument("--baseline", type=int, help="minutes of healthy baseline (default: per scenario)")
    batch.add_argument("--ramp", type=int, help="minutes of degradation before full incident (default: per scenario)")
    batch.add_argument("--start", help="ISO-8601 start time, e.g. 2026-12-08T10:00:00Z (default: per scenario)")
    batch.add_argument("--metrics-format", choices=METRICS_FORMATS, default="both")

    live = p.add_argument_group("live mode")
    live.add_argument("--live", action="store_true", help="stream in real time until Ctrl+C")
    live.add_argument("--healthy-seconds", type=int, default=config.LIVE_HEALTHY_SECONDS,
                      help="healthy period per cycle (default: %(default)s)")
    live.add_argument("--incident-seconds", type=int, default=config.LIVE_INCIDENT_SECONDS,
                      help="incident period per cycle (default: %(default)s)")
    live.add_argument("--cycles", type=int, help="stop after this many cycles (default: run forever)")
    live.add_argument("--metrics-host", default=config.METRICS_HOST, help="/metrics bind address (default: %(default)s)")
    live.add_argument("--metrics-port", type=int, default=config.METRICS_PORT,
                      help="/metrics port (default: %(default)s)")
    live.add_argument("--es-url", default=config.ELASTICSEARCH_URL, help="Elasticsearch URL (default: %(default)s)")
    live.add_argument("--es-index", default=config.ELASTICSEARCH_INDEX, help="log index (default: %(default)s)")
    live.add_argument("--no-es", action="store_true", help="don't send logs to Elasticsearch")

    args = p.parse_args(argv)
    if not args.list and not args.scenario:
        p.error("--scenario is required (or use --list)")
    if args.live:
        given = [f"--{name}" for name in BATCH_ONLY if getattr(args, name) is not None]
        if given:
            p.error(f"{', '.join(given)} only apply to batch mode; use --healthy-seconds/--incident-seconds")
        if not args.es_index.startswith("logs-payments-"):
            p.error("--es-index must match logs-payments-* so the index template applies")
    if args.step is None:
        args.step = config.LIVE_STEP_SECONDS if args.live else config.STEP_SECONDS
    if args.duration is None:
        args.duration = config.DURATION_MINUTES
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.list:
        for name, cls in SCENARIOS.items():
            print(f"{name:26} {cls.title}  (start {cls.default_start}, baseline {cls.default_baseline_minutes}m, "
                  f"ramp {cls.default_ramp_minutes}m)")
        return 0

    configs = SystemConfigs.load(args.configs_dir)
    names = list(SCENARIOS) if args.scenario == "all" else [args.scenario]
    if args.live:
        return live_main(args, configs, names)
    for name in names:
        try:
            timeline = build_timeline(SCENARIOS[name], start=args.start, duration_min=args.duration,
                                      baseline_min=args.baseline, ramp_min=args.ramp, step_s=args.step)
        except ValueError as e:
            print(f"error: {name}: {e}", file=sys.stderr)
            return 2
        m = run(name, configs=configs, timeline=timeline, seed=args.seed, output_dir=args.output_dir,
                metrics_format=args.metrics_format)
        total_logs = sum(m["log_counts"].values())
        print(f"{name}: {len(timeline.ticks())} samples x {len(m['metrics'])} metrics, {total_logs} log records, "
              f"incident at {m['timeline']['incident_start']} -> {args.output_dir / name}")
    return 0


def live_main(args: argparse.Namespace, configs: SystemConfigs, names: list[str]) -> int:
    from simulator.live import ElasticsearchSink, MetricsRegistry, NullSink, run_live, serve_metrics

    registry = MetricsRegistry()
    try:
        server = serve_metrics(registry, args.metrics_host, args.metrics_port)
    except OSError as e:
        print(f"error: cannot serve metrics on {args.metrics_host}:{args.metrics_port}: {e}", file=sys.stderr)
        return 2
    sink = NullSink() if args.no_es else ElasticsearchSink(args.es_url, args.es_index)
    incidents_path = args.output_dir / "live" / "incidents.ndjson"
    print(f"metrics: http://localhost:{args.metrics_port}/metrics", flush=True)
    print(f"logs:    {'disabled' if args.no_es else f'{args.es_url}/{args.es_index}'}", flush=True)
    print(f"answer key for eval: {incidents_path}", flush=True)
    try:
        run_live(names, configs, healthy_s=args.healthy_seconds, incident_s=args.incident_seconds,
                 step_s=args.step, seed=args.seed, registry=registry, sink=sink, incidents_path=incidents_path,
                 cycles=args.cycles)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    finally:
        server.shutdown()
        server.server_close()
    return 0
