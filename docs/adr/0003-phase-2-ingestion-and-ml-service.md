# ADR 0003 — Phase 2: Ingestion Pipeline & ML Service

**Status**: Accepted  
**Date**: 2026-11-30  
**Authors**: Build bot (Phase 2 implementation)

---

## Context

Phase 1 delivered a walking skeleton that extracts text from uploaded PDFs and publishes
`document.extracted` to the outbox. Phase 2 completes the ingestion pipeline by adding:

1. **Sentence-aware chunking** — split extracted text into overlapping passages suitable
   for dense retrieval.
2. **Vector embeddings** — encode each chunk with a small, CPU-friendly bi-encoder so
   the system works without GPU at development time.
3. **ML service** — a dedicated FastAPI microservice that owns model lifecycle and exposes
   `/embed`, `/rerank`, `/entail` endpoints consumed by workers.
4. **Retry with DLQ** — transient ML service failures retry with exponential backoff;
   messages that exhaust retries go to a Redis dead-letter stream and can be replayed.

---

## Decision

### Chunking (`retenera_ingest/chunking.py`)

- **Paragraph-first, then word-budget**: split each page on blank lines, accumulate
  paragraphs until `max_words=400` is reached (≈ 512 tokens for English prose).
- **Approximate token overlap** (`overlap_words=50`): avoids a full tokeniser dependency;
  acceptable precision for retrieval granularity at this phase.
- **Pure Python, no ML dependency** — chunking is deterministic and fast; tested without
  network.

### Embedding model

| Property | Value |
|----------|-------|
| Model | `BAAI/bge-small-en-v1.5` |
| Dimension | 384 |
| Size | ~130 MB |
| Licence | MIT |
| Hardware | CPU (MPS/CUDA auto-detected by sentence-transformers) |

Chosen because it is small enough to load on a CI runner (once) and ranks well on BEIR.
Can be swapped by changing `EMBED_MODEL` env var without code changes.

### Reranker & NLI

- Reranker: `cross-encoder/ms-marco-MiniLM-L-6-v2` — standard MRR cross-encoder.
- NLI: `cross-encoder/nli-MiniLM2-L6-H768` — entailment gate for citation verification
  (Phase 3+).  Loaded at startup but not called until Phase 3.

### pgvector index

```sql
create index on chunks using hnsw (embedding vector_cosine_ops) with (m=16, ef_construction=64);
```

- HNSW chosen over IVFFlat because it supports incremental inserts without rebuild.
- `m=16` / `ef_construction=64` are conservative defaults; tune in Phase 8 load testing.

### Event pipeline extension

```
document.uploaded  → EXTRACTED  → document.extracted
document.extracted → CHUNKED    → document.chunked
document.chunked   → EMBEDDED   → document.embedded
```

Each stage is idempotent via `status` field and `on conflict do nothing` on `chunks`.

### Retry / DLQ

- 5 attempts, base 2 s, max 30 s, full jitter (avoids thundering herd).
- DLQ stream: `dlq.events.document` — inspectable with `redis-cli xrange dlq.events.document - +`.
- Replay tool: `scripts/replay_dlq.py --stream events.document`.

---

## Consequences

- The ingest worker now depends on the ML service being reachable; in Compose the
  `worker-ingest` service gains `depends_on: ml: condition: service_healthy`.
- Model weights (~400 MB total) are excluded from the repo via `.gitignore`
  (`models_cache/`).
- CI unit tests mock `httpx` calls; integration tests require a live ML service or
  `SKIP_ML_TESTS=1`.
- Phase 3 retrieval can now do vector search against `chunks.embedding`.

---

## Phase 2 Gate Checklist

- [x] ADR written
- [x] Migration `0002_chunks.py` with HNSW + GIN tsvector indexes
- [x] `chunking.py` — no empty chunks, overlap correct, boundary-safe
- [x] `retenera_ml` service — `/embed`, `/rerank`, `/entail`, `/health`
- [x] Retry helper in `retenera_core.retry`
- [x] DLQ module in `retenera_core.dlq`
- [x] `replay_dlq.py` script
- [x] Unit tests: chunking invariants, retry, DLQ, ML endpoint mock
- [x] Integration test: UPLOADED → EMBEDDED pipeline
- [x] Drills: 04_kill_ml_service, 05_poison_pdf, 06_bulk_load
- [ ] CI green (integration job requires Docker Compose ML service)
- [ ] Eval gate: MRR@5 ≥ 0.4 on golden set (populated in Phase 3)
