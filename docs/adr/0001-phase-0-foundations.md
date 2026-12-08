# ADR 0001: Phase 0 Foundations

- **Status:** Accepted
- **Date:** 2026-11-29

## Context

Retenera requires a reproducible multi-service Python 3.12 monorepo where every service runs in Docker Compose, shares strongly typed core infrastructure, pins every dependency and image, and validates quality gates on every commit.

## Decisions

1. **Monorepo layout with shared `retenera-core` package**: Services (`api`, `relay`, `workers/ingest`) live under `services/` as independent installable distributions sharing `libs/retenera_core`.
2. **PostgreSQL 16 (`pgvector`) + raw SQL Alembic migrations**: `db/migrations/versions/0001_initial.py` initializes `vector`, `users`, `documents`, `outbox`, and `processed_events` with explicit DDL so index and constraint semantics stay transparent. Separate `n8n` database is created on container initialization via `infra/postgres/init.sql`.
3. **Structured observability from day one**: `structlog` JSON logs carry `service` and `correlation_id`, OpenTelemetry exports optional OTLP HTTP spans (`OTEL_EXPORTER_OTLP_ENDPOINT`), and `prometheus-client` exposes `/metrics` across API, relay, and workers.
4. **Profiled Compose stack**: Core runtime services run under the default profile, while `prometheus`, `grafana`, and `jaeger` live under `--profile obs`.
5. **Strict CI and pre-commit gates**: `ruff` (`E`, `F`, `I`, `UP`, `B`, `SIM`), `ruff format --check`, `mypy --strict`, `pytest`, and GitHub Actions workflows enforce quality with zero required CI secrets.

## Consequences

- Every local dependency and Docker image tag is pinned at project start.
- Future phases add new worker packages, migrations, and Compose services without changing core plumbing.
