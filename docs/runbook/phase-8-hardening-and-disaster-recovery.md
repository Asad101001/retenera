# Phase 8 Runbook — Hardening, Chaos & Disaster Recovery

## 1. Service Level Objectives (SLOs)

| Signal | Target | Alert Rule |
|---|---|---|
| API p95 latency | < 500 ms | `ReteneraHighApiLatency` |
| Outbox unsent backlog | < 100 rows | `ReteneraOutboxBacklogHigh` |
| Redis Stream pending | < 50 entries | `ReteneraStreamPendingStuck` |


## 2.1. Preflight the session-attempt uniqueness migration

Migration `0013` creates a unique partial index on
`attempts(session_id, question_id)`. Existing databases can contain multiple historical
attempts for the same question in one session, which would make that index creation fail.

Before upgrading an existing database, start only PostgreSQL and run the read-only preflight
against the exact database that will be migrated:

```powershell
docker compose --env-file .env -f infra/compose/docker-compose.yml up -d postgres
$env:DATABASE_URL = "postgresql+psycopg://retenera:retenera@localhost:5433/retenera"
uv run python scripts/preflight_migration_0013.py
```

A non-zero exit means duplicate rows exist. The script prints up to 20 duplicate groups and
does not modify data. Back up the database and review those attempts before proceeding.
Do not delete attempts to make the migration pass; if duplicate history must be detached
from a session, make that decision explicitly and preserve the attempt rows.

For a fresh database, the script reports that no legacy attempts need inspection.

## 3. Backup & Restore Drill

Create and verify a consistent `pg_dump`:

```bash
bash scripts/backup_restore.sh ./backups
```

Restore into a target database:

```bash
docker compose --env-file .env -f infra/compose/docker-compose.yml exec -T postgres \
  pg_restore -U retenera -d retenera --clean --if-exists < backups/retenera_YYYYMMDD_HHMMSS.dump
```

## 4. Chaos & Load Testing

Start the hardening profile (`pgbouncer` + `toxiproxy`):

```bash
docker compose --env-file .env -f infra/compose/docker-compose.yml --profile hardening up -d
python3 scripts/chaos_toxiproxy.py --latency-ms 1500
```

Run Locust load test:

```bash
locust -f scripts/locustfile.py --host http://localhost:8080
```
