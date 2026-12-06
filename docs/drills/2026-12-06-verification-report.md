# Verification & Drill Report — 2026-12-06

## Automated Quality & Evaluation Gates (Verified Locally & CI)

- **Lint & Format**: `ruff check .` and `ruff format --check .` — clean across 97 files.
- **Typecheck**: `mypy` (strict mode, Python 3.12) — 0 issues across 45 source files.
- **Unit Suite**: `pytest tests/unit` — 80+ unit tests covering event envelopes, blobstore, PDF extraction, chunking, retry/DLQ, circuit breaker, token bucket, LLM gateway fallback, SM-2 scheduling, retrieval RRF/NLI/lexical fallback, agent policy/idempotency/executors/backoff, and fail-closed HMAC webhooks.
- **Retrieval Golden Set**: `python scripts/eval_retrieval.py` — `MRR@5=1.000`, `abstain_acc=1.000`.
- **Docker Compose Smoke**: Fixed `services/ml/pyproject.toml` missing `opentelemetry-api` / `opentelemetry-sdk` dependency that caused FastAPI 0.165 native telemetry to return HTTP 500 on `/health`.
- **Integration & Invariants**: Expanded `tests/conftest.py` `clean` fixture to truncate all domain, learner, and agent tables with `RESTART IDENTITY CASCADE`.
