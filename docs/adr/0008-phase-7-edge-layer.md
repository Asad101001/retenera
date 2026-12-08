# ADR 0008 — Phase 7: Edge Layer (Digest, Capture, Signed Webhooks, n8n W5-W7)

**Status**: Accepted  
**Date**: 2026-12-04  

## Context

Phases 1–6 built the core ingestion, retrieval, knowledge, learner, and agent execution
engines. Phase 7 connects the external edge via n8n without placing business logic in n8n.

## Decision

1. **Daily Digest (`GET /edge/digest`)**: Aggregates due review counts, weakest concepts,
   pending Tier 1 approvals, and recent documents into a Telegram-ready summary.
2. **Capture Feed (`POST /edge/capture`)**: Accepts plain-text notes/URLs, deduplicates
   by SHA-256 `content_hash`, stores text in blobstore, inserts `EXTRACTED` document row,
   and enqueues `document.extracted` into the outbox so it enters chunking/embedding.
3. **Signed Idempotent Webhook (`POST /edge/webhooks/n8n`)**: Verifies
   `X-Retenera-Signature: sha256=<hex>` using constant-time HMAC-SHA256 when
   `N8N_HMAC_SECRET` is configured, and deduplicates replays via `processed_events`.
4. **n8n Workflows W5–W7**: `w5_daily_digest.json`, `w6_capture_feed.json`,
   `w7_weekly_retro.json`.
