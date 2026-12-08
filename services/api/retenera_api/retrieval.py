"""Hybrid retrieval: pgvector HNSW + Postgres FTS -> RRF -> cross-encoder rerank -> NLI gate."""

from __future__ import annotations

import re
import time
from typing import cast
from uuid import UUID

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import Connection, Engine, text

from retenera_core.config import Settings
from retenera_core.logging import get_logger
from retenera_core.metrics import RETRIEVAL_ABSTENTIONS, RETRIEVAL_SECONDS

log = get_logger("retenera.retrieval")

_FTS_STOPWORDS = {
    "the",
    "and",
    "for",
    "that",
    "with",
    "from",
    "this",
    "are",
    "was",
    "were",
    "what",
    "when",
    "where",
    "how",
    "why",
    "does",
    "did",
    "can",
    "you",
}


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
    degraded: bool = False


def build_or_tsquery(query: str) -> str:
    """Build an OR-joined tsquery string so natural-language queries match partial terms."""
    tokens = [
        t
        for t in re.findall(r"[a-zA-Z0-9]+", query.lower())
        if len(t) >= 2 and t not in _FTS_STOPWORDS
    ]
    if not tokens:
        tokens = re.findall(r"[a-zA-Z0-9]+", query.lower())
    return " | ".join(dict.fromkeys(tokens))


def query_to_hypothesis(query: str) -> str:
    """Convert a user question into a declarative grounding hypothesis for NLI."""
    cleaned = query.strip().rstrip("?!.")
    return f"This passage provides evidence to answer: {cleaned}."


def reciprocal_rank_fusion(
    *ranked_lists: list[UUID],
    k: int = 60,
) -> list[tuple[UUID, float]]:
    """Merge multiple ranked UUID lists using Reciprocal Rank Fusion (RRF)."""
    scores: dict[UUID, float] = {}
    for ranked in ranked_lists:
        for rank_idx, item_id in enumerate(ranked, start=1):
            scores[item_id] = scores.get(item_id, 0.0) + 1.0 / (k + rank_idx)
    return sorted(scores.items(), key=lambda pair: pair[1], reverse=True)


def _pg_vector(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.8f}" for v in vec) + "]"


def lexical_search(
    conn: Connection,
    *,
    user_id: UUID,
    query: str,
    pool_size: int = 20,
    document_id: UUID | None = None,
) -> list[dict[str, object]]:
    """Run OR-relaxed Postgres full-text search on chunks."""
    or_q = build_or_tsquery(query)
    if not or_q:
        return []
    doc_filter = "and c.document_id = :doc_id " if document_id is not None else ""
    params: dict[str, object] = {"user_id": user_id, "or_q": or_q, "pool": pool_size}
    if document_id is not None:
        params["doc_id"] = document_id

    rows = (
        conn.execute(
            text(
                "select c.id, c.document_id, d.filename, c.seq, c.page_num, c.text "
                "from chunks c join documents d on d.id = c.document_id "
                f"where d.user_id = :user_id "
                f"and c.tsv @@ to_tsquery('english', :or_q) {doc_filter}"
                "order by ts_rank_cd(c.tsv, to_tsquery('english', :or_q)) desc limit :pool"
            ),
            params,
        )
        .mappings()
        .all()
    )
    return [dict(r) for r in rows]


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
    """Run vector + tsvector FTS queries and merge with RRF."""
    doc_filter = "and c.document_id = :doc_id " if document_id is not None else ""
    params: dict[str, object] = {
        "user_id": user_id,
        "vec": _pg_vector(query_embedding),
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
    bm25_rows = lexical_search(
        conn, user_id=user_id, query=query, pool_size=pool_size, document_id=document_id
    )

    by_id: dict[UUID, dict[str, object]] = {}
    for row in [*[dict(r) for r in vec_rows], *bm25_rows]:
        cid = cast(UUID, row["id"])
        if cid not in by_id:
            by_id[cid] = row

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
    """Execute hybrid retrieval + rerank + declarative NLI gate with lexical fallback."""
    started = time.monotonic()
    k = top_k or settings.retrieval_top_k
    degraded = False

    try:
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
    except (httpx.HTTPError, OSError) as exc:
        log.warning("ml_embed_unavailable_falling_back_to_fts", error=str(exc)[:150])
        degraded = True
        with engine.connect() as conn:
            fts_rows = lexical_search(
                conn,
                user_id=user_id,
                query=query,
                pool_size=k,
                document_id=document_id,
            )
        candidates = [
            (row, 1.0 / (settings.retrieval_rrf_k + idx))
            for idx, row in enumerate(fts_rows, start=1)
        ]

    if not candidates:
        RETRIEVAL_ABSTENTIONS.labels("no_candidates").inc()
        RETRIEVAL_SECONDS.labels("abstained").observe(time.monotonic() - started)
        return QueryResponse(
            query=query,
            results=[],
            abstained=True,
            abstention_reason="no matching passages found",
            max_entailment_score=0.0,
            degraded=degraded,
        )

    passages = [str(row["text"]) for row, _ in candidates]
    if degraded:
        reranked = [((row, rrf), 0.0) for row, rrf in candidates[:k]]
    else:
        try:
            rerank_scores = _ml_rerank(settings.ml_base_url, query, passages)
            reranked = sorted(
                zip(candidates, rerank_scores, strict=True),
                key=lambda item: item[1],
                reverse=True,
            )[:k]
        except (httpx.HTTPError, OSError) as exc:
            log.warning("ml_rerank_unavailable", error=str(exc)[:150])
            degraded = True
            reranked = [((row, rrf), 0.0) for row, rrf in candidates[:k]]

    hypothesis = query_to_hypothesis(query)
    citations: list[Citation] = []
    for (row, rrf_score), rerank_score in reranked:
        passage_text = str(row["text"])
        entail_score = 0.0
        if not degraded:
            try:
                entail_probs = _ml_entail(settings.ml_base_url, passage_text, [hypothesis])
                entail_score = entail_probs[0] if entail_probs else 0.0
            except (httpx.HTTPError, OSError):
                degraded = True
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
    if not degraded and max_entail < settings.retrieval_entailment_threshold:
        RETRIEVAL_ABSTENTIONS.labels("low_entailment").inc()
        RETRIEVAL_SECONDS.labels("abstained").observe(time.monotonic() - started)
        return QueryResponse(
            query=query,
            results=[],
            abstained=True,
            abstention_reason="insufficient evidence entailment",
            max_entailment_score=max_entail,
            degraded=False,
        )

    RETRIEVAL_SECONDS.labels("degraded" if degraded else "grounded").observe(
        time.monotonic() - started
    )
    return QueryResponse(
        query=query,
        results=citations,
        abstained=False,
        max_entailment_score=max_entail,
        degraded=degraded,
    )
