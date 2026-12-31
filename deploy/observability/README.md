# Observability — Prometheus + Grafana

> **Compatibility:** this monitoring configuration uses the metrics exposed by the current HTTP API v1 contract. SDK, gateway/image and Helm versions are independent; see the [API reference](../../docs/api-reference.md) for the metrics contract.

Before starting, set a unique `GRAFANA_ADMIN_PASSWORD`. Compose fails if it
is missing; there is no default admin password. Both service ports bind to
`127.0.0.1` by default. For remote access, deliberately change the bind address
and place both services behind an authenticated TLS ingress. Prometheus has no
built-in authentication.

Basic monitoring stack for the Synapse Memory engine. The engine already exposes a
dependency-free Prometheus text endpoint at `GET /metrics` (port `8008`); this stack
just scrapes it and renders a dashboard.

## What you get

- **Prometheus** scrapes the engine every 15s and evaluates the checked-in
  `prometheus/alerts.yml` rules every 15s.
- **Grafana** (port `3001`) auto-loads a "Synapse Memory" dashboard with:
  - memories indexed, engine up, embedding dimension, rate-limiter backend
  - request rate + p95 latency per endpoint
  - auth failures + rate-limit rejections
  - subject-erasure outcomes and supplementary erasure-audit persistence
  - fail-closed audit-persistence failures
  - uncertain API-key create/revoke/rotate/confirm responses
  - API-key recovery-purge batch successes/failures, envelopes purged, batch-cap hits
  - DB pool utilization, packed tokens, retrieval candidates

Security-operation counters use fixed outcome labels only, contain no customer
identifiers, and are local to each engine process. Scrape every replica. A
recovery-purge batch-cap hit is an investigation signal, not proof of a remaining
backlog; correlate it with the last-success timestamp and database state.

Prometheus loads the version-controlled rules in `prometheus/alerts.yml` and
evaluates them locally. Firing alerts are visible in the Prometheus UI. This
stack does **not** configure Alertmanager receivers or deliver email, chat, or
paging notifications. Configure and test an authenticated Alertmanager (or
managed alerting service) separately before relying on out-of-band notification.

## Alert rules and notification delivery

The bundled Prometheus rule group covers engine scrape unavailability, elevated
5xx rates, database-pool saturation, partial/failed subject erasure,
supplementary erasure-audit persistence failures, fail-closed audit-persistence
failures, recovery-purge batch failures, stale purge success, saturated purge
cycles, and missing security metrics. Prometheus evaluates and displays these
alerts; **this Compose stack does not configure notification delivery**. Connect
Prometheus to an operator-managed Alertmanager or managed alerting service and
configure an authenticated receiver (for example, an on-call system) before
relying on paging or email notifications.

Validate changes locally with:

```bash
docker run --rm --entrypoint=promtool \
  -v "$PWD/deploy/observability/prometheus:/etc/prometheus:ro" \
  prom/prometheus:v2.53.0 check config /etc/prometheus/prometheus.yml
docker run --rm --entrypoint=promtool \
  -v "$PWD/deploy/observability/prometheus:/etc/prometheus:ro" \
  prom/prometheus:v2.53.0 check rules /etc/prometheus/alerts.yml
```

The CI deployment-smoke job runs the same `promtool` checks. The alerts use the current bounded request-status and database-pool metrics; they do not create customer-identifier labels. The engine scrape alert cannot detect a Prometheus process outage, so monitor the monitoring stack through an external service.

## Quick start (Docker Compose)

```bash
# 1. Start the application stack (creates the shared network)
docker compose --env-file deploy/.env -p synapse -f deploy/docker-compose.yml up -d

# 2. Start monitoring
export GRAFANA_ADMIN_PASSWORD="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
docker compose --env-file deploy/.env -p synapse -f deploy/observability/docker-compose.yml up -d

# Grafana: http://localhost:3001
# Prometheus: http://localhost:9090
```

The shared network name is controlled by `SYNAPSE_NETWORK_NAME` in `deploy/.env`;
pass the same env file to both Compose commands.

## Standalone Prometheus (no Docker)

```bash
# Adjust prometheus/prometheus.yml target to "localhost:8008", then:
prometheus --config.file=deploy/observability/prometheus/prometheus.yml
```

## Metrics reference

See `docs/api-reference.md` → `GET /metrics`, and `docs/ops-runbook.md` for the
triage mapping (e.g. `synapse_db_pool_in_use/size`, `synapse_rate_limit_rejections_total`).
