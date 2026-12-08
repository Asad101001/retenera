# ADR 0005 — Phase 4: Knowledge Layer & Multi-Provider LLM Gateway

**Status**: Accepted  
**Date**: 2026-11-30  

## Context

Phase 3 grounded passages from uploaded PDFs. Phase 4 builds a persistent concept graph
(`concepts`, `concept_edges`, `questions`) and introduces a resilient LLM gateway for
optional concept/question authoring while preserving the **LLM Last** and **Degrade, Do
Not Die** invariants.

## Decision

1. **Circuit Breaker (`retenera_core.breaker`)**: Per-provider state machine
   (`CLOSED -> OPEN -> HALF_OPEN`), tripping after `failure_threshold=5` failures and
   probing after `recovery_timeout=30s`.
2. **Token Bucket Rate Limiter (`retenera_core.ratelimit`)**: Thread-safe per-provider
   token bucket protecting upstream RPM/TPM quotas.
3. **LLM Gateway (`retenera_core.llm`)**: Routes requests to Groq primary (`llama-3.3-70b-versatile`)
   with automatic fallback to Gemini (`gemini-2.0-flash`). When all providers are open,
   rate-limited, or unconfigured, requests are logged to Redis `deferral.events.llm` and
   `LLMUnavailableError` is raised.
4. **Deterministic Fallback (`retenera_analysis.extractor`)**: If the LLM gateway is
   unavailable or returns invalid JSON, `extract_deterministic()` extracts concepts and
   active-retenera prompts directly from sentences so ingestion never stalls.
5. **Migration `0003_knowledge_graph.py`**: Adds `concepts`, `concept_edges`, and
   `questions` tables.
