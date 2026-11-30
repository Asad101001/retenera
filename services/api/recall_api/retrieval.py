"""Hybrid retrieval: pgvector HNSW + Postgres FTS -> RRF -> cross-encoder rerank -> NLI gate."""

from __future__ import annotations

import time
from typing import cast
from uuid import UUID

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import Connection, Engine, text

from recall_core.config import Settings
from recall_core.metrics import RETRIEVAL_ABSTENTIONS, RETRIEVAL_SECONDS


class Citation(BaseModel):
    chunk_id: UUID
    document_id: UUID
    filename: str
    seq: int
    page_num: int
    text: str
    rrf_score: float
    rerank_score: float
    entailment_score: float


class QueryRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    document_id: UUID | None = None
    top_k: int | None = Field(default=None, ge=1, le=20)


class QueryResponse(BaseModel):
    query: str
    results: list[Citation]
    abstained: bool
    abstention_reason: str | None = None
    max_entailment_score: float = 0.0


def reciprocal_rank_fusion(
    *ranked_lists: list[UUID],
    k: int = 60,
) -> list[tuple[UUID, float]]:
    """Merge multiple ranked UUID lists using Reciprocal Rank Fusion (RRF).

    Score for each item is ``sum(1 / (k + rank))`` across lists where it appears
    (1-based rank). Deterministic tie-breaking by insertion order.
    """
    scores: dict[UUID, float] = {}
    for ranked in ranked_lists:
        for rank_idx, item_id in enumerate(ranked, start=1):
            scores[item_id] = scores.get(item_id, 0.0) + 1.0 / (k + rank_idx)
    return sorted(scores.items(), key=lambda pair: pair[1], reverse=True)


def _pg_vector(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.8f}" for v in vec) + "]"


def hybrid_search(
    conn: Connection,
    *,
    user_id: UUID,
    query: str,
    query_embedding: list[float],
    pool_size: int = 20,
    rrf_k: int = 60,
    document_id: UUID | None = None,
) -> list[tuple[dict[str, object], float]]:
    """Run vector + tsvector FTS queries and merge with RRF.

    Returns a list of ``(row_dict, rrf_score)`` ordered by RRF score descending.
    """
    doc_filter = "and c.document_id = :doc_id " if document_id is not None else ""
    params: dict[str, object] = {
        "user_id": user_id,
        "vec": _pg_vector(query_embedding),
        "q": query,
        "pool": pool_size,
    }
    if document_id is not None:
        params["doc_id"] = document_id

    vec_rows = (
        conn.execute(
            text(
                "select c.id, c.document_id, d.filename, c.seq, c.page_num, c.text "
                "from chunks c join documents d on d.id = c.document_id "
                f"where d.user_id = :user_id and c.embedding is not null {doc_filter}"
                "order by c.embedding <=> cast(:vec as vector) limit :pool"
            ),
            params,
        )
        .mappings()
        .all()
    )

    bm25_rows = (
        conn.execute(
            text(
                "select c.id, c.document_id, d.filename, c.seq, c.page_num, c.text "
                "from chunks c join documents d on d.id = c.document_id "
                f"where d.user_id = :user_id "
                f"and c.tsv @@ plainto_tsquery('english', :q) {doc_filter}"
                "order by ts_rank_cd(c.tsv, plainto_tsquery('english', :q)) desc limit :pool"
            ),
            params,
        )
        .mappings()
        .all()
    )

    by_id: dict[UUID, dict[str, object]] = {}
    for row in [*vec_rows, *bm25_rows]:
        cid = cast(UUID, row["id"])
        if cid not in by_id:
            by_id[cid] = dict(row)

    vec_ids = [cast(UUID, r["id"]) for r in vec_rows]
    bm25_ids = [cast(UUID, r["id"]) for r in bm25_rows]
    fused = reciprocal_rank_fusion(vec_ids, bm25_ids, k=rrf_k)[:pool_size]
    return [(by_id[cid], score) for cid, score in fused]


def _ml_embed(ml_base_url: str, query: str) -> list[float]:
    with httpx.Client(base_url=ml_base_url.rstrip("/"), timeout=30.0) as client:
        resp = client.post("/embed", json={"texts": [query]})
        resp.raise_for_status()
        embeddings = cast(list[list[float]], resp.json()["embeddings"])
        return embeddings[0]


def _ml_rerank(ml_base_url: str, query: str, passages: list[str]) -> list[float]:
    with httpx.Client(base_url=ml_base_url.rstrip("/"), timeout=30.0) as client:
        resp = client.post("/rerank", json={"query": query, "passages": passages})
        resp.raise_for_status()
        return cast(list[float], resp.json()["scores"])


def _ml_entail(ml_base_url: str, premise: str, hypotheses: list[str]) -> list[float]:
    with httpx.Client(base_url=ml_base_url.rstrip("/"), timeout=30.0) as client:
        resp = client.post("/entail", json={"premise": premise, "hypotheses": hypotheses})
        resp.raise_for_status()
        return cast(list[float], resp.json()["entailment_probs"])


def retrieve_and_ground(
    engine: Engine,
    *,
    user_id: UUID,
    query: str,
    settings: Settings,
    document_id: UUID | None = None,
    top_k: int | None = None,
) -> QueryResponse:
    """Execute full Phase 3 RAG retrieval pipeline with NLI abstention gate."""
    started = time.monotonic()
    k = top_k or settings.retrieval_top_k
    q_vec = _ml_embed(settings.ml_base_url, query)

    with engine.connect() as conn:
        candidates = hybrid_search(
            conn,
            user_id=user_id,
            query=query,
            query_embedding=q_vec,
            pool_size=settings.retrieval_rerank_pool,
            rrf_k=settings.retrieval_rrf_k,
            document_id=document_id,
        )

    if not candidates:
        RETRIEVAL_ABSTENTIONS.labels("no_candidates").inc()
        RETRIEVAL_SECONDS.labels("abstained").observe(time.monotonic() - started)
        return QueryResponse(
            query=query,
            results=[],
            abstained=True,
            abstention_reason="no matching passages found",
            max_entailment_score=0.0,
        )

    passages = [str(row["text"]) for row, _ in candidates]
    rerank_scores = _ml_rerank(settings.ml_base_url, query, passages)
    reranked = sorted(
        zip(candidates, rerank_scores, strict=True),
        key=lambda item: item[1],
        reverse=True,
    )[:k]

    citations: list[Citation] = []
    for (row, rrf_score), rerank_score in reranked:
        passage_text = str(row["text"])
        entail_probs = _ml_entail(settings.ml_base_url, passage_text, [query])
        entail_score = entail_probs[0] if entail_probs else 0.0
        citations.append(
            Citation(
                chunk_id=cast(UUID, row["id"]),
                document_id=cast(UUID, row["document_id"]),
                filename=str(row["filename"]),
                seq=int(cast(int, row["seq"])),
                page_num=int(cast(int, row["page_num"])),
                text=passage_text,
                rrf_score=rrf_score,
                rerank_score=rerank_score,
                entailment_score=entail_score,
            )
        )

    max_entail = max((c.entailment_score for c in citations), default=0.0)
    if max_entail < settings.retrieval_entailment_threshold:
        RETRIEVAL_ABSTENTIONS.labels("low_entailment").inc()
        RETRIEVAL_SECONDS.labels("abstained").observe(time.monotonic() - started)
        return QueryResponse(
            query=query,
            results=[],
            abstained=True,
            abstention_reason="insufficient evidence entailment",
            max_entailment_score=max_entail,
        )

    RETRIEVAL_SECONDS.labels("grounded").observe(time.monotonic() - started)
    return QueryResponse(
        query=query,
        results=citations,
        abstained=False,
        max_entailment_score=max_entail,
    )
