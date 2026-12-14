# Retenera

> **Turn material into mastery.**  
> An autonomous, event-driven study engine that transforms lecture PDFs and notes into searchable evidence, concept graphs, spaced-repetition reviews, and bounded agentic study plans.

*(Internal Python packages retain the `retenera_*` namespace while the public product and repository identity are **Retenera**.)*

---

## Overview

Collecting knowledge is not the same as retaining it. **Retenera** bridges ingestion and retention through a disciplined, event-driven architecture:

1. **LLM Last**: Deterministic code handles extraction, chunking, hybrid retrieval, SM-2 scheduling, and candidate generation. LLMs only assist with concept/quiz authoring. If a provider is configured but unavailable, analysis events are retried and then dead-lettered rather than storing low-quality output; deterministic extraction is used only when no provider is configured.
2. **Degrade, Do Not Die**: Search, ingestion, scheduling, and tracking work with zero LLM access; retrieval falls back to Postgres full-text search if the ML service is unreachable.
3. **Closed Action Space**: The agent only proposes and executes typed actions (`review_concept`, `generate_quiz`, `schedule_session`, `request_material`) with Tier 0 (pre-authorized) and Tier 1 (human approval) gating.
4. **Events as Source of Truth**: State transitions and outbox events share an ACID transaction; Redis Streams consumer groups provide at-least-once delivery with `processed_events` idempotency and dead-letter replay.
5. **Single-User Scope (Current)**: Queries and jobs currently scope by a configured `DEFAULT_USER_ID` (no multi-user authentication layer yet). Webhook ingestion fails closed unless `N8N_HMAC_SECRET` is configured.

---

## Architecture & Tech Stack

| Component | Technology | Role |
| :--- | :--- | :--- |
| **Runtime** | Python 3.12 | Monorepo across API, relay, ML service, and 4 workers |
| **Database & Vector** | PostgreSQL 16 + pgvector | ACID state, transactional outbox, HNSW vectors, FTS, concept graph, `agent_jobs` |
| **Message Broker** | Redis 8 (Streams) | Consumer groups, `XAUTOCLAIM` recovery, DLQ streams, LLM deferral queue |
| **Object Storage** | MinIO | S3-compatible PDF and extracted text storage |
| **Gateway & Ingress** | Traefik v3 + FastAPI | Reverse proxy, OpenAPI, HTMX UI, fail-closed HMAC webhooks |
| **ML Service** | `sentence-transformers` (CPU) | `BAAI/bge-small-en-v1.5` (384-dim), `ms-marco-MiniLM-L-6-v2` reranker, `nli-MiniLM2-L6-H768` |
| **Agent Execution** | Custom PostgreSQL Job Queue | `FOR UPDATE SKIP LOCKED`, lease recovery, heartbeat renewal, exponential backoff, `strategy_stats` bandit weighting |
| **Edge & Automation** | n8n (`w1`–`w7`) | Scheduled ticks, Telegram digests, capture webhooks, Tier 1 approval callbacks |
| **Observability** | OpenTelemetry, Prometheus, Grafana, Jaeger | Correlation IDs, SLO alert rules, dashboards, distributed traces |
| **Hardening (`hardening` profile)** | PgBouncer, Toxiproxy, Locust, `pg_dump` | Transaction pooling, fault injection, load tests, DR verification |

---

## Implemented Phases (0–8)

- **Phase 0–1**: Foundations, Compose core, Alembic, transactional outbox relay, Redis Streams consumer, PyMuPDF ingest worker.
- **Phase 2**: Dedicated CPU ML service (`/embed`, `/rerank`, `/entail`), sentence-aware chunking, retry with exponential backoff, DLQ + `scripts/replay_dlq.py`.
- **Phase 3**: Hybrid search (pgvector HNSW + OR-relaxed Postgres FTS), Reciprocal Rank Fusion, cross-encoder reranking, declarative NLI grounding check & abstention, lexical fallback, CI eval gate.
- **Phase 4**: Concept graph (`concepts`, `concept_edges` with evidence & confidence, `questions`), `worker-analysis`, circuit breaker, token bucket, Groq→Gemini LLM gateway.
- **Phase 5**: SM-2 spaced repetition, `attempts`, `learner_state`, `question_schedule`, `worker-learner`, `/review` UI, idempotent `/ticks/*`.
- **Phase 6**: Typed agent planner (`POST /agent/runs`), Tier 0/1 approval gates, `worker-agent` (`agent_jobs` with `FOR UPDATE SKIP LOCKED`, heartbeats, retry backoff, persistent `study_sessions` & `material_requests`, idempotent grounded quiz generation, bandit `strategy_stats` weighting).
- **Phase 7**: Edge layer (`/edge/digest`, `/edge/capture`, fail-closed HMAC `/edge/webhooks/n8n`), n8n workflows `w4`–`w7`.
- **Phase 8**: PgBouncer & Toxiproxy (`hardening` profile), Prometheus SLO alerts, Locust load test, `scripts/backup_restore.sh`, DR runbook.

---

## Quickstart

```bash
cp .env.example .env
# Set INTERNAL_API_TOKEN, N8N_ENCRYPTION_KEY, N8N_HMAC_SECRET (and optional GROQ_API_KEY / GEMINI_API_KEY)
docker compose --env-file .env -f infra/compose/docker-compose.yml up -d --build --wait
```

Verify locally without Docker (Python 3.12 and uv required).

**Windows PowerShell:**

```powershell
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements-dev.txt
.venv\Scripts\ruff.exe check .
.venv\Scripts\ruff.exe format --check .
.venv\Scripts\mypy.exe
.venv\Scripts\pytest.exe tests\unit
.venv\Scripts\python.exe scripts\eval_retrieval.py
```

**Linux / macOS:**

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy
.venv/bin/pytest tests/unit
.venv/bin/python scripts/eval_retrieval.py
```

### Integration tests with Docker

Start only the test dependencies first so the migration preflight can run before the app stack:

```powershell
docker compose --env-file .env -f infra/compose/docker-compose.yml up -d postgres redis
$env:TEST_DATABASE_URL = "postgresql+psycopg://retenera:retenera@localhost:5433/retenera_test"
$env:TEST_REDIS_URL = "redis://localhost:6379/15"
$env:REQUIRE_INTEGRATION = "1"
.venv\Scripts\pytest.exe tests\integration tests\invariants
```

The integration test fixture migrates the dedicated `retenera_test` database to the current head and clears its test tables between tests. Do not point it at your application database. After testing, stop only the dependencies you started:

```powershell
docker compose --env-file .env -f infra/compose/docker-compose.yml stop postgres redis
```

See [Phase 8 Hardening & DR Runbook](docs/runbook/phase-8-hardening-and-disaster-recovery.md) for migration preflight, chaos, load testing, and backup/restore procedures.
