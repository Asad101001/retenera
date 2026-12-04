# Review of phases 2 to 4

Scope: commit `9ee6159`. Lint, mypy and all tests pass at that commit.

## Fixed in the Phase 5 patch

| Finding | Evidence | Fix |
|---|---|---|
| DLQ replay was broken. A dead-lettered event was stored without its `event` field, so a replay was dropped as malformed. The handler also committed the event as processed, and the document stayed `CHUNKED` forever. | Reproduced against real Postgres and Redis | `DeadLetter` exception, original message format preserved, no processed record, document annotated |
| Poison messages could redeliver forever. Only the ML failure path reached the DLQ. | Code reading | Delivery counting with `MAX_DELIVERIES` |
| Gemini API key sent in the URL, so any HTTP error message or deferral record could contain it | Code reading | Header-based auth, tests assert the key is absent |
| `worker-analysis` not in Compose or Prometheus, so concepts and questions were never generated in the stack | `docker-compose.yml` | Added, with API keys passed through |
| Drills 04 to 06 call helpers that do not exist | `scripts/drills/_lib.sh` | Helpers added |

## Open backlog (not changed here, needs the ML models to validate)

| Priority | Finding | Suggested fix |
|---|---|---|
| High | The grounding gate asks whether the passage entails the query. A question is not a claim, so scores are not meaningful. | Gate on a calibrated rerank score, and run NLI on generated answer sentences |
| High | Full-text search uses `plainto_tsquery`, which ANDs every term, so natural-language queries rarely match the lexical branch | `websearch_to_tsquery` or OR semantics, then re-measure on the golden set |
| High | Concept extraction falls back to the first three long words of a sentence as the concept name and a generic prompt as the question. This is the default path with no API key. | spaCy noun chunks plus YAKE keywords, embedding clustering, template questions |
| Medium | Concept edges link consecutive concepts as `related` with no evidence or confidence. There are no `prerequisite` edges. | Store source, confidence and evidence chunk ids, add prerequisite heuristics |
| Medium | Only the first 10 chunks of a document are analysed, silently | Process all chunks or record that analysis was truncated |
| Medium | LLM calls and the ML retry loop run inside the open database transaction | Move external calls outside the transaction, or rely on redelivery for backoff |
| Medium | Rate limiter and circuit breaker are per process, so N workers multiply the quota. A half-open breaker lets every caller through. | Redis-backed bucket and breaker state, single probe in half-open |
| Medium | LLM deferrals are written to `deferral.events.llm` but nothing consumes them, so deferred enrichment never happens | Deferral consumer that re-runs analysis |
| Low | One `/entail` HTTP call per citation, and no fallback to lexical search when the ML service is down | Batch the call, degrade to full-text only |
| Low | HNSW with a user filter can return fewer rows than requested once there are many users | pgvector iterative scan, or partition by user |
