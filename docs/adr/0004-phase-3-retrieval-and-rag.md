# ADR 0004 — Phase 3: Hybrid Retrieval, Reranking & NLI Abstention

**Status**: Accepted  
**Date**: 2026-11-30  

## Context

Phase 2 populated `chunks` with 384-dim `BAAI/bge-small-en-v1.5` embeddings (HNSW index)
and English `tsvector` (GIN index). Phase 3 exposes grounded retrieval over these chunks
without calling an LLM.

## Decision

1. **Hybrid search**: Run dense cosine similarity (`embedding <=> :vec::vector`) and sparse
   BM25-style ranking (`plainto_tsquery` + `ts_rank_cd`) in parallel against `chunks`,
   taking top-20 from each.
2. **Reciprocal Rank Fusion (RRF)**: Merge both ranked lists via `sum(1 / (60 + rank))`
   so score calibration differences between cosine distance and `ts_rank_cd` do not
   skew fusion.
3. **Cross-encoder rerank**: Score the fused top-20 pool with `POST /rerank`
   (`ms-marco-MiniLM-L-6-v2`) and select top-`k` (default 5).
4. **NLI entailment gate & abstention**: Score each top-`k` passage against the query via
   `POST /entail` (`nli-MiniLM2-L6-H768`). If `max(entailment_probs) < 0.35` (or no
   candidates match), abstain (`abstained=true`, `results=[]`) and increment
   `retenera_retrieval_abstentions_total`.
5. **Golden-set eval gate**: `evals/golden_set/retrieval_eval.json` +
   `scripts/eval_retrieval.py` gates CI on MRR@5 >= 0.4 and abstention accuracy >= 0.8.

## Consequences

- Zero LLM calls in the retrieval path ("LLM Last" principle).
- `POST /query` returns verifiable citations (`chunk_id`, `document_id`, `page_num`,
  `rrf_score`, `rerank_score`, `entailment_score`) or explicitly abstains.
