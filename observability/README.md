# Local LGTM Observability Stack

Local **Loki + Grafana + Tempo + Mimir + Grafana Alloy** stack running via Docker Compose, tuned for personal development machines (localhost-only port bindings, 7-day automatic retention, zero-login local Grafana admin, and persistent Docker volumes).

## Endpoints

| Service | Local URL | Purpose |
| :--- | :--- | :--- |
| **Grafana** | `http://localhost:3000` | Dashboards & Explore UI (opens directly with no login; `admin` / `admin` for admin edits) |
| **Alloy OTLP gRPC** | `localhost:4317` | OpenTelemetry gRPC receiver (logs, traces, metrics) |
| **Alloy OTLP HTTP** | `http://localhost:4318` | OpenTelemetry HTTP receiver (`/v1/logs`, `/v1/traces`, `/v1/metrics`) |
| **Loki** | `http://localhost:3100` | Direct Loki push (`/loki/api/v1/push`) & OTLP (`/otlp/v1/logs`) |
| **Tempo** | `http://localhost:3200` | Distributed trace backend |
| **Mimir** | `http://localhost:9009` | Prometheus-compatible metrics backend (`/api/v1/push`, `/prometheus`) |
| **Alloy UI** | `http://localhost:12345` | Live pipeline debugger & discovered targets |

---

## 4 Ways to Send Local Project Logs

### 1. Docker Containers (Zero Config / Automatic)
Grafana Alloy automatically discovers and tails all running Docker containers on your machine (`source="docker"`), setting `service_name` to the Compose service or container name and `project` to the Compose project.
- To opt out a noisy container, add the label `observability.logs: "false"` in its `docker-compose.yml`.

### 2. Local Log Files (`./logs`)
Any non-Docker project running directly on your host can write `.log` or `.jsonl` files into `/home/pdavis/dev/observability/logs`:
- `/home/pdavis/dev/observability/logs/my-api.log` -> `service_name="my-api"`, `source="file"`
- `/home/pdavis/dev/observability/logs/my-api/worker.log` -> `service_name="my-api"`, `source="file"`

Tip: If your project writes logs inside its own repo, create a folder in `./logs/<project-name>` or pipe output with `tee`:
```bash
npm run dev 2>&1 | tee -a /home/pdavis/dev/observability/logs/my-webapp.log
```
*(Note: Docker bind-mounts cannot follow symlinks that point outside `./logs`; either write directly into `./logs` or add extra host paths to `alloy.volumes` in `docker-compose.yml`.)*

### 3. OpenTelemetry SDKs (Node, Python, Go, Rust, Java)
Point any OpenTelemetry-enabled application at Alloy on `localhost:4317` (gRPC) or `http://localhost:4318` (HTTP):
```bash
export OTEL_SERVICE_NAME="my-project"
export OTEL_EXPORTER_OTLP_ENDPOINT="http://localhost:4318"
export OTEL_EXPORTER_OTLP_PROTOCOL="http/protobuf"
export OTEL_LOGS_EXPORTER="otlp"
export OTEL_TRACES_EXPORTER="otlp"
export OTEL_METRICS_EXPORTER="otlp"
```
JSON logs or OTel logs containing `trace_id` automatically link to traces in Tempo inside Grafana.

### 4. Direct HTTP Push to Loki (Pino, Winston, Python, curl)
Libraries like `pino-loki`, `winston-loki`, or `python-logging-loki` can push directly to `http://localhost:3100`:
```bash
curl -X POST http://localhost:3100/loki/api/v1/push \
  -H "Content-Type: application/json" \
  -d "{\"streams\":[{\"stream\":{\"service_name\":\"cli-test\",\"source\":\"http\"},\"values\":[[\"$(date +%s%N)\",\"hello from local app\"]]}]}"
```

---

## Common Commands

```bash
# Start or update the stack
docker compose up -d

# Check container status & logs
docker compose ps
docker compose logs -f alloy

# Stop the stack (keeps data volumes)
docker compose down

# Stop and wipe all stored logs/metrics/traces
docker compose down -v
```
