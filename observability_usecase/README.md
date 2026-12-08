# Observability Use Case: Payment Service

A proof-of-concept observability stack built around a small FastAPI **Payment Service**. The service is instrumented with OpenTelemetry and sends **traces, metrics and logs** to an OpenTelemetry Collector. The Collector forwards each signal to its own backend:

| Signal  | Path                                                   | Where to view it      |
|---------|--------------------------------------------------------|-----------------------|
| Traces  | App → OTel Collector → **Tempo**                       | Grafana (Tempo data source) |
| Metrics | App → OTel Collector → **Prometheus** (scrape `:8889`) | Prometheus / Grafana  |
| Logs    | App → OTel Collector → **Elasticsearch**               | Kibana                |
| Alerts  | Prometheus rules → **Alertmanager** → email            | Alertmanager UI / inbox |

## Architecture

```
                    ┌──────────────────────┐
                    │  Payment Service     │
                    │  (FastAPI, :8000)    │
                    │  OTel SDK: traces,   │
                    │  metrics, logs       │
                    └──────────┬───────────┘
                               │ OTLP gRPC :4317
                               ▼
                    ┌──────────────────────┐
                    │  OTel Collector      │
                    │  (contrib 0.160.0)   │
                    └───┬────────┬────────┬┘
              traces    │ metrics│        │ logs
                        ▼        ▼        ▼
                   ┌───────┐ ┌──────────┐ ┌───────────────┐
                   │ Tempo │ │Prometheus│ │ Elasticsearch │
                   └───┬───┘ └────┬─────┘ └──────┬────────┘
                       │          │ alerts       │
                       │          ▼              ▼
                       │   ┌─────────────┐   ┌────────┐
                       │   │Alertmanager │   │ Kibana │
                       │   │  → email    │   └────────┘
                       ▼   └─────────────┘
                   ┌─────────┐
                   │ Grafana │
                   └─────────┘
```

## Project layout

```
observability_usecase/
├── docker-compose.yaml        # Runs the whole stack
├── app/                       # Payment Service (FastAPI)
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── main.py                # App entry point: wires up logging, telemetry, routes
│   ├── routes.py              # GET /payment, which simulates latency and failures
│   ├── telemetry.py           # OTel tracer/meter providers + custom metrics
│   ├── logger_setup.py        # OTel log bridge (Python logging → OTLP)
│   └── logger.py              # JSON log formatter (not currently wired in)
├── otel/
│   └── otel-collector.yaml    # Receivers, processors and exporters per signal
├── prometheus/
│   ├── prometheus.yml         # Scrapes the collector and points to Alertmanager
│   └── alert_rules.yml        # HighLatency, HighErrorRate, HighRAM rules
├── alertmanager/
│   └── alertmanager.yml       # Email routing (SMTP)
└── tempo/
    └── tempo.yaml             # Tempo OTLP receiver and local storage
```

## The Payment Service

`GET /payment` simulates a payment:

1. Generates a short `payment_id` and a random `amount` (100 to 5000).
2. Sleeps 1.1 to 3.2 seconds to simulate processing latency.
3. Fails about **50%** of the time with HTTP 500 (`"Insufficient balance"`).
4. Emits structured logs (`payment_id`, `amount`, `endpoint`, `latency_ms`, `reason`) that are correlated with the active trace.

### Custom metrics (`app/telemetry.py`)

| Metric                         | Type             | Description                                   |
|--------------------------------|------------------|-----------------------------------------------|
| `payment_success_total`        | Counter          | Successful payments                           |
| `payment_failed_total`         | Counter          | Failed payments                               |
| `http_500_total`               | Counter          | HTTP 500 responses from `/payment`            |
| `payment_processing_seconds`   | Histogram (s)    | Processing time of successful payments        |
| `system_ram_usage_mb`          | Observable gauge | Host RAM in use (MB), read with `psutil`      |

FastAPI auto-instrumentation also produces the standard HTTP server spans and metrics.

### Alert rules (`prometheus/alert_rules.yml`)

| Alert           | Condition                                             | For | Severity |
|-----------------|-------------------------------------------------------|-----|----------|
| `HighLatency`   | p95 HTTP request duration > 1s over 5m                | 2m  | critical |
| `HighErrorRate` | rate of HTTP 500 responses > 2/s over 5m              | 1m  | warning  |
| `HighRAM`       | `system_ram_usage_mb` > 900                           | 5m  | critical |

## Getting started

### Prerequisites

- Docker and Docker Compose
- About 4 GB of free RAM (Elasticsearch and Kibana need the most)

### Run the stack

```bash
cd observability_usecase
docker compose up --build -d
```

### Generate traffic

```bash
# One request
curl http://localhost:8000/payment

# Continuous load (bash)
while true; do curl -s http://localhost:8000/payment; echo; done
```

```powershell
# Continuous load (PowerShell)
while ($true) { try { Invoke-RestMethod http://localhost:8000/payment } catch { $_.Exception.Message } }
```

### Service endpoints

| Service           | URL                          | Notes                                  |
|-------------------|------------------------------|----------------------------------------|
| Payment Service   | http://localhost:8000        | API docs at `/docs`                    |
| Prometheus        | http://localhost:9090        | Queries, targets, alerts               |
| Alertmanager      | http://localhost:9091        | Mapped from container port 9093        |
| Grafana           | http://localhost:3000        | Default login `admin` / `admin`        |
| Tempo             | http://localhost:3200        | Tempo HTTP API                         |
| Kibana            | http://localhost:5601        | Log exploration                        |
| Elasticsearch     | http://localhost:9200        | Security disabled (local use only)     |
| Collector metrics | http://localhost:8889/metrics| Prometheus exporter endpoint           |
| Collector OTLP    | `localhost:4317` (gRPC), `localhost:4318` (HTTP) |                    |

### Explore the signals

- **Metrics:** open Prometheus and query `payment_success_total`, `payment_failed_total` or `system_ram_usage_mb`. Check **Status → Targets** to confirm the `otel` job is up.
- **Alerts:** open Prometheus → **Alerts** to see rule state, then Alertmanager for fired notifications.
- **Traces:** in Grafana, add a **Tempo** data source with URL `http://tempo:3200`, then search for the `payment-service` service in **Explore**.
- **Logs:** in Kibana, create a data view that matches the indices written by the Collector's Elasticsearch exporter (for example `logs-*`) and filter on `payment_id` or the trace ID.
- **Collector debug output:** `docker compose logs -f otel-collector` prints every span, metric and log record it receives.

### Stop the stack

```bash
docker compose down
```

## Configuring email alerts

`alertmanager/alertmanager.yml` routes all alerts to one email receiver over SMTP (Office 365 by default). Replace the placeholders `<SENDER_EMAIL>`, `<SMTP_APP_PASSWORD>` and `<RECIPIENT_EMAIL>` with your own values before you use it, and don't commit the real values.

> **Note:** `docker-compose.yaml` does not currently mount `alertmanager/alertmanager.yml`, so Alertmanager starts with its built-in default config. To use this file, add a volume to the `alertmanager` service:
>
> ```yaml
>   alertmanager:
>     image: prom/alertmanager
>     ports:
>       - "9091:9093"
>     volumes:
>       - ./alertmanager/alertmanager.yml:/etc/alertmanager/alertmanager.yml
> ```

> **Security:** do not commit real SMTP passwords. Keep credentials out of version control, for example by using Alertmanager's `smtp_auth_password_file` with a git-ignored secret file, or by generating the config from environment variables.

## Known limitations

This is a POC, and some parts are not finished yet:

- Grafana has no provisioned data sources or dashboards. You add Tempo and Prometheus by hand.
- The `HighLatency` and `HighErrorRate` rules refer to `http_server_request_duration_bucket` and `http_server_request_count`. The metric names that FastAPI instrumentation and the Collector's Prometheus exporter actually produce depend on the library versions. Check `http://localhost:8889/metrics` and change the rule expressions to match.
- `app/logger.py` (a JSON formatter) is not used. Logging is set up by `app/logger_setup.py`.
- Elasticsearch runs with security turned off, and Tempo stores data in `/tmp` inside the container. Neither is suitable for production.
- Python dependencies in `requirements.txt` are not pinned to specific versions.
