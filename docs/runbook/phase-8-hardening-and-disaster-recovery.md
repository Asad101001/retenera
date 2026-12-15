# Phase 8 Runbook — Hardening, Chaos & Disaster Recovery

## 1. Service Level Objectives (SLOs)

| Signal | Target | Alert Rule |
|---|---|---|
| API p95 latency | < 500 ms | `ReteneraHighApiLatency` |
| Outbox unsent backlog | < 100 rows | `ReteneraOutboxBacklogHigh` |
| Redis Stream pending | < 50 entries | `ReteneraStreamPendingStuck` |


## 2. Preflight the session-attempt uniqueness migration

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

## 3. Ingestion dead-letter recovery

Ingestion dead-letter state is stage-specific. Migration `0015` adds
`documents.dlq_event_type`, which records the event that failed:

| Event | Required document state before DLQ | Replay resumes |
|---|---|---|
| `document.uploaded` | `UPLOADED` | PDF extraction |
| `document.extracted` | `EXTRACTED` | Chunk creation |
| `document.chunked` | `CHUNKED` | Embedding |

A worker may resume a document from `DLQ` only when its event type matches
`dlq_event_type`. Successful stage transitions clear the marker. A stale upload
event therefore cannot resume extraction after the document has already advanced.

Inspect messages before replay:

```powershell
uv run python scripts/replay_dlq.py --stream events.document --dry-run
```

Check that the dependency responsible for the failure is healthy (for example, MinIO
for upload processing or the ML service for embedding). Start the relevant worker,
then replay a small batch:

```powershell
uv run python scripts/replay_dlq.py --stream events.document --batch 20
```

The script moves messages back to the original Redis stream; it does not itself process
them. The matching consumer must be running. Verify the document state and worker logs
after replay.

**Legacy records:** documents already in `DLQ` before migration `0015` have a null
`dlq_event_type`. Their original failing stage cannot be inferred safely from the
document row alone. Do not bulk-set the marker or replay by guesswork. Inspect the
original Redis DLQ event and its payload, confirm the matching document stage, and
repair only the records whose provenance is clear. Back up the database before any
manual repair.

## 4. Grounded question verification

Existing sessions can contain questions created before grounding verification was
introduced. If `GET /due?session_id=...` returns HTTP 409 with an unverified legacy
question warning, do not complete the session manually or mark those cards grounded.
Cancel the affected session through `POST /agent/sessions/{session_id}/cancel`, then
schedule a fresh session. The completion invariant intentionally counts every assigned
item; silently hiding an unverified item would otherwise leave a session that cannot
complete.

LLM-authored question answers are checked twice before being stored as grounded:
source-overlap validation and local NLI entailment against the source passage together
with the proposed question. A failed or unavailable verifier does not approve the card.
Analysis events remain retryable and may eventually be dead-lettered; agent generation
falls back to a cloze copied from a source sentence when it can do so safely, otherwise
it creates no card.

The ML service exposes separate liveness and readiness checks. `/health` only confirms
that the HTTP process is alive; it can return 200 while model downloads are still running.
Use `/ready` to confirm that all three models (embedding, reranking, and NLI) are loaded:

```powershell
Invoke-RestMethod http://localhost:8001/ready
```

A 503 response with `model_state: loading` is expected during first startup. A 503
response with `model_state: failed` reports the exception class in `model_error`; inspect
the ML container logs and restart the service after resolving the underlying issue. Compose
waits for readiness before starting ingestion, analysis, and agent workers. The NLI model
can be CPU- and memory-intensive on first startup. Restore ML readiness before replaying
analysis events from the DLQ.
Do not manually set `questions.grounded = true` to bypass failed verification.

The agent planner only proposes concept reviews when at least one grounded question exists.
Its review action advances due dates only for grounded questions, including when an older queued
action is executed. Concepts with no grounded questions remain eligible for quiz regeneration;
legacy ungrounded cards are not treated as existing review coverage.

## 5. Durable outbound webhook recovery

The relay claims each pending webhook with a fresh `lease_token` and `lease_expires_at`.
A worker may mark a delivery delivered or failed only while its token still matches and
its lease is unexpired. If a relay crashes, another relay may reclaim the row after the
lease expires. Results from the previous owner are rejected and cannot overwrite the new
owner's attempt state.

Inspect delivery state with `GET /edge/webhook-deliveries?status=pending` or
`?status=failed`. Retry a terminal failure with
`POST /edge/webhook-deliveries/{delivery_id}/retry`; this resets attempts and clears
any stale lease fields. Outbound delivery remains at-least-once across network ambiguity:
receivers should persist and deduplicate the `x-idempotency-key` header rather than assume
a timed-out request was never accepted.

The Redis stream relay queues `WAITAOF 1 0` on the same Redis connection as its
`XADD` commands before setting the PostgreSQL outbox rows' `sent_at` markers. This closes the acknowledged-write/AOF-fsync crash
window that exists with Redis' default `appendfsync everysec` policy. The relay requires
Redis 7.2 or newer and AOF enabled; the Compose Redis service enables AOF. If Redis does
not confirm a local AOF fsync within the one-second wait, the PostgreSQL transaction is
rolled back and the outbox rows remain eligible for retry. A retry can create duplicate
stream entries if the original write was durable but its acknowledgement was lost, so
consumers must continue deduplicating by event ID through `processed_events`.

## 6. Backup & Restore Drill

Create and verify a consistent `pg_dump`:

```bash
bash scripts/backup_restore.sh ./backups
```

Restore into a target database:

```bash
docker compose --env-file .env -f infra/compose/docker-compose.yml exec -T postgres \
  pg_restore -U retenera -d retenera --clean --if-exists < backups/retenera_YYYYMMDD_HHMMSS.dump
```

## 7. Chaos & Load Testing

Start the hardening profile (`pgbouncer` + `toxiproxy`):

```bash
docker compose --env-file .env -f infra/compose/docker-compose.yml --profile hardening up -d
python3 scripts/chaos_toxiproxy.py --latency-ms 1500
```

Run Locust load test:

```bash
locust -f scripts/locustfile.py --host http://localhost:8080
```
