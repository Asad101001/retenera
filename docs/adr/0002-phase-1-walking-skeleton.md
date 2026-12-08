# ADR 0002: Phase 1 Walking Skeleton

- **Status:** Accepted
- **Date:** 2026-11-29

## Context

Phase 1 delivers the end-to-end ingestion walking skeleton: PDF upload, blob storage, transactional outbox, Redis Streams relay, PDF text extraction worker, status API with minimal HTMX UI, metrics/traces, and n8n W1 doc-ready notification.

## Decisions

1. **Content-addressed idempotent upload**: `POST /documents` computes SHA-256 of validated PDF bytes, stores the blob under `raw/{user_id}/{content_hash}.pdf`, and executes `INSERT ... ON CONFLICT (user_id, content_hash) DO NOTHING`. Duplicate uploads return HTTP 200 (`duplicate: true`) with the original document record and emit no duplicate outbox event.
2. **Transactional Outbox with `FOR UPDATE SKIP LOCKED`**: Document rows and `document.uploaded` outbox rows commit in one Postgres transaction. `retenera_relay` claims batches with `SKIP LOCKED`, pipelines `XADD` into `events.document`, and marks rows sent, preventing duplicate publishes across concurrent relays and preserving events during Redis outages.
3. **Idempotent `StreamConsumer` + PEL recovery**: `retenera_ingest` joins consumer group `ingest`, reclaims stale pending messages via `XAUTOCLAIM`, deduplicates via `INSERT INTO processed_events ... ON CONFLICT DO NOTHING` inside the handler transaction, and `XACK`s only after commit.
4. **Cross-platform worker consumer identity**: Worker consumer IDs use `platform.node()` rather than POSIX-only `os.uname()`.
5. **Graceful degradation for n8n W1**: `retenera_core.webhooks.send_signed_webhook` sends HMAC-SHA256 signed `document.extracted` notifications via post-commit hooks only when `N8N_DOC_READY_WEBHOOK_URL` is configured, never blocking or failing ingestion if n8n or Telegram is unavailable.

## Consequences

- Transient worker crashes leave unacknowledged messages in Redis PEL for automatic reclaim without double-applying side effects.
- Permanent extraction failures (`no extractable text`, encrypted or unreadable PDFs) transition documents to `FAILED`, emit `document.failed`, and ack the message cleanly.
