# ADR 0007 — Phase 6B: Agent Execution Engine & Knowledge Quality

**Status**: Accepted  
**Date**: 2026-12-04  

## Context

Phase 6A persisted `agent_runs`, `proposed_actions`, `agent_steps`, `audit_log`, and
`strategy_stats`, but approved actions remained idle in PostgreSQL with no background
worker to execute them, no lease recovery, and no execution audit trail. In addition,
Phase 4's deterministic concept extractor only processed the first 10 chunks and used
the first 3 words of a sentence as the concept name.

## Decision

1. **PostgreSQL Durable Job Queue (`agent_jobs`)**: Migration `0006` adds `agent_jobs`
   with `status in ('queued', 'running', 'completed', 'failed')`, `lease_owner`,
   `lease_expires_at`, `attempts`, and `max_attempts`.
2. **Safe Claiming & Crash Recovery (`retenera_agent.worker.AgentWorker`)**:
   - Claims jobs with `FOR UPDATE SKIP LOCKED` across `status = 'queued'` or expired
     leases (`status = 'running' and lease_expires_at < now()`).
   - Executes inside the closed 4-action space (`review_concept`, `generate_quiz`,
     `schedule_session`, `request_material`), writes `audit_log`, updates
     `strategy_stats`, and transitions `agent_runs` to `completed` or `failed`.
3. **Prompt-Injection Guard**: `sanitize_context()` strips directive patterns from
   untrusted document chunks before quiz generation.
4. **Knowledge Quality**:
   - `retenera_analysis.extractor.extract_deterministic` prioritizes explicit definitions,
     capitalized technical phrases, and TF-weighted non-stopword terms.
   - `AnalysisHandler.on_document_embedded` processes all chunks and records
     `evidence_chunk_id` + `confidence` + `prerequisite` cues on `concept_edges`.
