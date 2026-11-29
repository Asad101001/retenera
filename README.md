# Recall

> **Autonomous study engine** that transforms lecture PDFs, notes, and articles into searchable evidence and concept graphs, measures actual knowledge retention, and proactively bridges the gap through grounded quizzes, spaced repetition, and supervised planning.

---

## Overview

Collecting knowledge is not the same as retaining it. **Recall** is designed to attack the gap between ingestion and retention through a disciplined, event-driven architecture combining distributed systems, agentic AI, and robust systems design.

### Core Principles

1. **LLM Last**: Deterministic code handles extraction, chunking, rules, scoring, and scheduling. The LLM only authors content, resolves borderline ambiguities, and selects among pre-scored options.
2. **Degrade, Do Not Die**: Search, ingestion, scheduling, and tracking work even with zero LLM access. LLM tasks are deferred and retried.
3. **Closed Action Space**: The agent cannot invent arbitrary actions—it only selects from typed schemas and deterministic candidates.
4. **Events as Source of Truth**: State transitions and outbox events are transactional; derived views can be rebuilt by replaying events.
5. **Evidence & Confidence on Every Inferred Fact**: Every concept link, quiz question, and agent action maintains provenance chunk IDs and confidence scores.
6. **Measure Everything**: Metrics, distributed traces, and automated evals govern all changes and CI gates.

---

## Monorepo Layout

```text
recall/
├── services/
│   ├── api/                 # FastAPI gateway, minimal UI (Jinja2 + HTMX), upload & tick endpoints
│   ├── relay/               # Transactional outbox relay to Redis Streams
│   ├── ml/                  # Dedicated embedding, reranking, and NLI entailment service (CPU)
│   └── workers/
│       ├── ingest/          # PDF text extraction and chunking pipeline
│       ├── analysis/        # Concept extraction, knowledge graph, question generation
│       └── agent/           # LangGraph-based proactive & conversational study agent
├── libs/
│   └── recall_core/         # Core shared library
│       ├── events/          # Event schemas, correlation IDs & versioning
│       ├── outbox/          # Transactional outbox pattern implementation
│       ├── streams/         # Redis Streams consumer groups & ack handling
│       ├── retry/           # Exponential backoff with jitter & DLQ routing
│       ├── breaker/         # Circuit breaker state management
│       ├── ratelimit/       # Token bucket rate limiting (Redis-backed)
│       ├── llm/             # Provider-agnostic gateway (Groq, Gemini fallback)
│       ├── logging/         # Structured JSON logging (structlog)
│       └── tracing/         # OpenTelemetry trace correlation & propagation
├── db/
│   └── migrations/          # Alembic database migrations (PostgreSQL + pgvector)
├── n8n/
│   └── workflows/           # Orchestration workflows (ticks, digests, Telegram bot alerts/approvals)
├── infra/
│   ├── compose/             # Docker Compose configurations (core, obs, chaos profiles)
│   ├── docker/              # Shared service Dockerfile
│   ├── postgres/            # Postgres initialization SQL (creates n8n database)
│   ├── traefik/             # Reverse proxy and gateway
│   ├── prometheus/          # Metrics collection
│   ├── grafana/             # Dashboards and visualization
│   ├── jaeger/              # Distributed tracing backend
│   └── toxiproxy/           # Fault injection and chaos testing
├── tests/
│   ├── unit/                # Unit tests: chunking, scoring, SM-2, candidate rules
│   ├── integration/         # Integration tests: compose pipeline on fixture PDFs
│   ├── invariants/          # Invariant checks: state transitions, idempotency, deduplication
│   └── fixtures/            # Test PDFs and sample study materials
├── evals/
│   ├── golden_set/          # Labelled question benchmarks, retrieval & grounding tests
│   └── agent_scenarios/     # Agent reliability, action selection, and policy evaluations
├── scripts/
│   ├── drills/              # Operational drills and failure-recovery scenarios
│   ├── chaos/               # Chaos engineering scripts
│   └── load/                # Locust load testing suite
├── docs/
│   ├── adr/                 # Architectural Decision Records
│   ├── drills/              # Recorded drill observations and explanations
│   ├── runbook/             # Incident runbooks and maintenance guides
│   └── architecture/        # In-depth architectural designs and build plans
└── .github/
    └── workflows/           # CI/CD pipelines (lint, unit tests, integration, evals, security)
```

---

## Tech Stack & Architecture

| Component | Technology | Role |
| :--- | :--- | :--- |
| **Language & Runtime** | Python 3.12 | Monorepo implementation across services and workers |
| **Primary Database** | PostgreSQL 16 + pgvector | Persistent state, outbox, HNSW vector search, concept graph |
| **Message Broker** | Redis 7 (Streams) | At-least-once event delivery, consumer groups, delayed retry queues |
| **Object Storage** | MinIO | S3-compatible raw document and file storage |
| **Gateway & Ingress** | Traefik / FastAPI | Routing, rate limiting, HMAC-authenticated endpoints |
| **ML & Embeddings** | Hugging Face (`bge-small-en-v1.5`, Cross-Encoders) | Local CPU embeddings (384-dim), reciprocal rank reranking, NLI checks |
| **Agent Orchestration** | LangGraph | State machine with PostgreSQL checkpoints, scoped candidate rules |
| **External Scheduler & Edge** | n8n | Date-keyed idempotent cron triggers, Telegram notifications & approvals |
| **Observability** | OpenTelemetry, Prometheus, Grafana, Jaeger, structlog | End-to-end trace correlation IDs, metrics, structured JSON logs |
| **Chaos & Resilience** | Toxiproxy, Locust | Network latency/fault injection, load testing, circuit breakers |

---

## Build Plan

- **Phase 0: Foundations** – Repo scaffolding, compose core, Alembic, structured logging, CI
- **Phase 1: Walking Skeleton** – Document ingestion, MinIO storage, outbox relay, Redis Streams, status API
- **Phase 2: Ingestion & ML Service** – Core pipeline track, chunking, local embeddings, retry/DLQ mechanics
- **Phase 3: Retrieval (RAG)** – Hybrid search (BM25 + pgvector HNSW), cross-encoder rerank, citation entailment, golden set evals
- **Phase 4: Knowledge Layer & LLM Gateway** – Concept graph, question generation, multi-provider gateway (Groq/Gemini fallback)
- **Phase 5: Learner Model & Ticks** – SM-2 spaced repetition scheduler, mastery calculations, n8n tick jobs
- **Phase 6: Agent** – Scoped candidate generation, LangGraph execution loop, policy tiers (human-in-the-loop approvals)
- **Phase 7: Edge Orchestration** – Daily study digests, Telegram bot integration, capture feeds
- **Phase 8: Hardening** – Observability dashboards, Toxiproxy drills, connection pooling, Locust benchmarks

---

## Quickstart (Phase 0 & Phase 1)

### 1. Local Development & Quality Checks

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements-dev.txt
python scripts/make_fixtures.py
ruff check .
ruff format --check .
mypy
pytest tests/unit
```

### 2. Full Stack with Docker Compose

```bash
cp .env.example .env
# Core stack (Postgres + pgvector, Redis, MinIO, Migrate, API, Relay, Worker-Ingest, n8n, Traefik)
docker compose --env-file .env -f infra/compose/docker-compose.yml up -d --build --wait

# Optional: include Prometheus, Grafana, and Jaeger tracing
OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318 \
  docker compose --env-file .env -f infra/compose/docker-compose.yml --profile obs up -d --build --wait

# Run end-to-end smoke checks against Traefik gateway
python scripts/smoke.py
```

- **Minimal UI / Gateway**: `http://localhost:8080/`
- **OpenAPI Docs**: `http://localhost:8080/docs`
- **n8n Workflows**: `http://localhost:5678` (see [n8n/README.md](n8n/README.md) for W1 setup)
- **Grafana / Prometheus / Jaeger (`obs` profile)**: `http://localhost:3000`, `http://localhost:9090`, `http://localhost:16686`

---

## Documentation

Full architectural specifications and decision rationale can be found in [docs/architecture/Recall Final Architecture and Build Plan.md](docs/architecture/Recall%20Final%20Architecture%20and%20Build%20Plan.md).
