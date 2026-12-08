# ADR 0009 — Phase 8: Hardening, Connection Pooling, Chaos & DR

**Status**: Accepted  
**Date**: 2026-12-04  

## Context

With Phases 0–7 complete, Retenera needs production-mimic operational hardening:
connection pooling, fault-injection tooling, load benchmarks, SLO alert rules, and
verified backup/restore procedures.

## Decision

1. **PgBouncer (`hardening` profile)**: Transaction-mode pooling (`POOL_MODE=transaction`)
   fronting Postgres on `127.0.0.1:6432`.
2. **Toxiproxy (`hardening` profile) + `scripts/chaos_toxiproxy.py`**: Deterministic
   latency and connection fault injection for chaos drills.
3. **Locust (`scripts/locustfile.py`)**: Reproducible load test covering `/health`,
   `/summary`, `/edge/digest`, `/due`, and `/concepts`.
4. **Prometheus SLO Alerts (`infra/prometheus/alerts.yml`)**: Rules for p95 API latency,
   outbox backlog, and stuck Redis Stream pending entries.
5. **Backup/Restore (`scripts/backup_restore.sh` + DR runbook)**: Automated `pg_dump`
   plus `pg_restore --list` archive verification.
