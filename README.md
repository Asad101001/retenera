# Retenera

> **Turn material into mastery.**  
> An autonomous, event-driven study engine that transforms lecture PDFs and notes into searchable evidence, concept graphs, spaced-repetition reviews, and bounded agentic study plans.

*(Internal Python packages retain the `retenera_*` namespace while the public product and repository identity are **Retenera**.)*

---

## Overview

Collecting knowledge is not the same as retaining it. **Retenera** bridges ingestion and retention through a disciplined, event-driven architecture:

1. **LLM Last**: Deterministic code handles extraction, chunking, hybrid retrieval, SM-2 scheduling, and candidate generation. LLMs only assist with concept/quiz authoring. If a provider is configured but unavailable, analysis events are retried and then dead-lettered rather than storing low-quality output; deterministic extraction is used only when no provider is configured. LLM-authored answers must pass source-overlap checks and local NLI entailment verification before they can be marked grounded.
2. **No hosted LLM required for core flows**: PDF extraction, chunking, local embeddings, search, and review scheduling do not require a Groq or Gemini key. The local ML service is still used for embeddings and reranking; retrieval can fall back to Postgres full-text search if that service is unavailable.
3. **Closed Action Space**: The agent only proposes and executes typed actions (`review_concept`, `generate_quiz`, `schedule_session`, `request_material`) with Tier 0 (pre-authorized) and Tier 1 (human approval) gating.
4. **Events as Source of Truth**: State transitions and outbox events share an ACID transaction; Redis Streams consumer groups provide at-least-once delivery with `processed_events` idempotency. Dead-letter records retain the failed ingestion event type so replay resumes only the matching document stage.
5. **Single-User Scope (Current)**: Queries and jobs currently scope by a configured `DEFAULT_USER_ID` (no multi-user authentication layer yet). Webhook ingestion fails closed unless `N8N_HMAC_SECRET` is configured.

---

## Project status and boundaries

Retenera is an actively hardened, single-user engineering project—not a production-ready multi-tenant service. The current API does not provide a complete user authentication and authorization layer. Keep the default Compose deployment on a trusted local machine; do not expose its ports directly to the internet.

The values in `.env.example` are development defaults, not production secrets. Replace them before sharing a machine or enabling integrations. Configure `GROQ_API_KEY` or `GEMINI_API_KEY` only when you want hosted LLM-backed concept and question authoring. The local ML service downloads model weights on first start and can be CPU- and disk-intensive.

The current application scope is one configured owner. Multi-user isolation, public deployment, and production secret management are not claimed as implemented. Only questions marked as grounded are offered for review or counted as available; unverified legacy cards remain hidden until they are regenerated or independently verified. Both document analysis and agent quiz generation require source-overlap checks and local NLI entailment for LLM-authored answers. Agent generation can fall back to a source-sentence cloze; if semantic verification is unavailable and no valid cloze exists, it abstains instead of storing an unchecked card.

Legacy study sessions may still reference unverified questions. The session queue
returns HTTP 409 for these sessions rather than hiding an item and making completion
impossible. Cancel the affected session with `POST /agent/sessions/{session_id}/cancel`
and create a new session; do not manually mark the old question as grounded.

## How the pipeline fits together

```mermaid
flowchart LR
    A[PDF upload] --> B[PostgreSQL + MinIO]
    B --> C[Transactional outbox]
    C --> D[Relay]
    D --> E[Redis Streams]
    E --> F[Ingest worker]
    F --> G[Local ML service]
    F --> H[Chunks + embeddings]
    H --> I[Analysis worker]
    I --> J[Concepts + grounded questions]
    J --> K[Learning API + learner worker]
    K --> L[Reviews + mastery]
    L --> M[Bounded agent planner]
```

Document ingestion moves through `UPLOADED → EXTRACTED → CHUNKED → EMBEDDED`. A dead-lettered document records `dlq_event_type` (`document.uploaded`, `document.extracted`, or `document.chunked`). This stage marker is required: a replay may resume only the stage that actually failed, and stale events cannot move a later-stage document backwards. See the ingestion recovery section in the [operations runbook](docs/runbook/phase-8-hardening-and-disaster-recovery.md).

Redis delivery is **at least once**, not exactly once. Consumers use a processed-event record and guarded database transitions to make repeated delivery safe. External side effects may still be repeated when a process fails between the external action and its database acknowledgement; use the supplied idempotency keys where supported.

Outbound webhook deliveries also use at-least-once semantics. The relay assigns a fresh lease token to each claim and only accepts success/failure updates from the current unexpired owner. A crashed relay becomes reclaimable after lease expiry. Receivers should deduplicate using the `x-idempotency-key` header because a network failure after remote acceptance can still cause a retry.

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

1. Copy `.env.example` to `.env` (`Copy-Item .env.example .env` in PowerShell, or `cp .env.example .env` on Linux/macOS).
2. Change the development credentials and secrets in `.env`, especially `POSTGRES_PASSWORD`, `MINIO_ROOT_PASSWORD`, `INTERNAL_API_TOKEN`, and `N8N_ENCRYPTION_KEY`.
3. Set `N8N_HMAC_SECRET` when using the n8n webhook integration. Hosted LLM keys are optional.

```bash
docker compose --env-file .env -f infra/compose/docker-compose.yml up -d --build --wait
```

Open the application through Traefik at [http://localhost:8080](http://localhost:8080). The n8n editor is at [http://localhost:5678](http://localhost:5678), and the MinIO console is at [http://localhost:9001](http://localhost:9001). These Compose ports are bound to loopback by default.

The ML service exposes `/health` for process liveness and `/ready` for model readiness. First startup may take several minutes while embedding, reranking, and NLI weights are loaded or downloaded. Compose waits for ML readiness before starting the ingestion, analysis, and agent workers; a `503` from `http://localhost:8001/ready` while the model state is `loading` is expected.

The API likewise exposes `/health` for process liveness and `/ready` for PostgreSQL, Redis, and blob-store readiness. Compose waits for API readiness before starting Traefik, so the gateway does not route traffic to an API whose dependencies are unavailable.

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

The default test URLs target the dedicated `retenera_test` database and Redis DB 15.
The integration suite runs its own migrations and truncates test tables, so never point
`TEST_DATABASE_URL` at the application's `retenera` database. The Compose Redis service
has no authentication configured and is bound to loopback; keep it on a trusted machine
and do not expose port 6379 to a network.

Start only the test dependencies before running the integration suite:

```powershell
docker compose --env-file .env -f infra/compose/docker-compose.yml up -d postgres redis
$env:TEST_DATABASE_URL = "postgresql+psycopg://retenera:retenera@localhost:5433/retenera_test"
$env:TEST_REDIS_URL = "redis://localhost:6379/15"
$env:REQUIRE_INTEGRATION = "1"
.venv\Scripts\pytest.exe tests\integration tests\invariants
```

To run the full containerized stack before exercising workflows, use `make up` (or the
PowerShell equivalent `docker compose --env-file .env -f infra/compose/docker-compose.yml
up -d --build --wait`). Run `python scripts/smoke.py` to verify PDF upload, ingestion,
duplicate detection, scanned-PDF failure handling, and malformed document IDs through
the Traefik gateway. Check all long-running services with `make ps` and `make logs`.

The integration test fixture migrates the dedicated `retenera_test` database to the current head and clears its test tables between tests. Do not point it at your application database. After testing, stop only the dependencies you started:

```powershell
docker compose --env-file .env -f infra/compose/docker-compose.yml stop postgres redis
```

### Inspect and replay dead-lettered events

Use a dry run before replaying messages. The command reads Redis using the `REDIS_URL` from your environment:

```powershell
uv run python scripts/replay_dlq.py --stream events.document --dry-run
uv run python scripts/replay_dlq.py --stream events.document --batch 20
```

Replay returns messages to the original stream; the matching worker must be running. For ingestion events, the database stage marker must match the event being replayed. Legacy `DLQ` rows created before migration `0015` have no reliable stage marker and are intentionally not guessed during replay. Inspect those records and their original DLQ payload before manually repairing them.

See [Phase 8 Hardening & DR Runbook](docs/runbook/phase-8-hardening-and-disaster-recovery.md) for migration preflight, chaos, load testing, and backup/restore procedures.
