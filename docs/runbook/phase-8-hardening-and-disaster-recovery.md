# Phase 8 Runbook — Hardening, Chaos & Disaster Recovery

## 1. Service Level Objectives (SLOs)

| Signal | Target | Alert Rule |
|---|---|---|
| API p95 latency | < 500 ms | `ReteneraHighApiLatency` |
| Outbox unsent backlog | < 100 rows | `ReteneraOutboxBacklogHigh` |
| Redis Stream pending | < 50 entries | `ReteneraStreamPendingStuck` |

## 2. Backup & Restore Drill

Create and verify a consistent `pg_dump`:

```bash
bash scripts/backup_restore.sh ./backups
```

Restore into a target database:

```bash
docker compose --env-file .env -f infra/compose/docker-compose.yml exec -T postgres \
  pg_restore -U retenera -d retenera --clean --if-exists < backups/retenera_YYYYMMDD_HHMMSS.dump
```

## 3. Chaos & Load Testing

Start the hardening profile (`pgbouncer` + `toxiproxy`):

```bash
docker compose --env-file .env -f infra/compose/docker-compose.yml --profile hardening up -d
python3 scripts/chaos_toxiproxy.py --latency-ms 1500
```

Run Locust load test:

```bash
locust -f scripts/locustfile.py --host http://localhost:8080
```
