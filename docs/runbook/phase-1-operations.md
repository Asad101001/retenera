# Phase 1 Operations Runbook

## Starting and Stopping

- Start core stack (`postgres`, `redis`, `minio`, `migrate`, `api`, `relay`, `worker-ingest`, `n8n`, `traefik`):
  `make up`
- Start core + observability stack (`prometheus`, `grafana`, `jaeger` + OTLP tracing enabled):
  `make up-obs`
- Check container status / logs:
  `make ps` / `make logs`
- The standard stack also starts `worker-analysis`, `worker-learner`, and `worker-agent`;
  these consume analysis, learning, and agent jobs respectively. The `obs` profile adds
  Prometheus, Grafana, and Jaeger. The `hardening` profile adds PgBouncer and Toxiproxy.
- Stop / wipe volumes:
  `make down` / `make nuke`

## Endpoints (Local)

- Gateway & minimal UI: `http://localhost:8080/`
- OpenAPI docs: `http://localhost:8080/docs`
- Health / Readiness: `http://localhost:8080/health`, `http://localhost:8080/ready`
- MinIO Console: `http://localhost:9001`
- n8n UI: `http://localhost:5678`
- Prometheus / Grafana / Jaeger (`obs` profile): `http://localhost:9090`, `http://localhost:3000`, `http://localhost:16686`

Redis is bound to loopback but has no authentication in the development Compose setup.
Do not publish port 6379 or attach this service to an untrusted network. Use a dedicated
`retenera_test` database and Redis database 15 for integration tests; the test fixture
migrates and clears those test tables.

## Troubleshooting

### Documents remain in `UPLOADED`
1. Check `retenera_outbox_unsent` on `relay:9100/metrics` or inspect Postgres:
   `select count(*) from outbox where sent_at is null;`
2. Verify `relay` logs (`make logs`) and Redis connectivity (`redis-cli ping`).

### Messages stuck in Redis PEL
1. Inspect pending entries:
   `redis-cli xpending events.document ingest`
2. Verify `worker-ingest` is running and `CLAIM_IDLE_MS` has elapsed for dead consumers to trigger `XAUTOCLAIM`.
