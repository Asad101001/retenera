"""Integration tests for Phase 3 hybrid search against Postgres + pgvector."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Engine, text

from retenera_api.retrieval import hybrid_search

DEFAULT_USER = UUID("00000000-0000-0000-0000-000000000001")


def test_hybrid_search_combines_vector_and_fts(clean: None, engine: Engine) -> None:
    vec_a = "[" + ",".join(["0.9"] + ["0.0"] * 383) + "]"
    vec_b = "[" + ",".join(["0.0", "0.9"] + ["0.0"] * 382) + "]"
    with engine.begin() as conn:
        doc_id = conn.execute(
            text(
                "insert into documents (user_id, filename, content_type, content_hash, "
                "object_key, size_bytes, status) "
                "values (:u, 'study.pdf', 'application/pdf', 'hash-p3', "
                "'raw/p3.pdf', 100, 'EMBEDDED') returning id"
            ),
            {"u": DEFAULT_USER},
        ).scalar_one()
        conn.execute(
            text(
                "insert into chunks (document_id, seq, page_num, text, embedding) values "
                "(:d, 0, 1, 'Transactional outbox guarantees reliable event delivery.', "
                "cast(:va as vector)), "
                "(:d, 1, 2, 'Spaced repetition SM-2 schedules review intervals.', "
                "cast(:vb as vector))"
            ),
            {"d": doc_id, "va": vec_a, "vb": vec_b},
        )

    q_vec = [0.9] + [0.0] * 383
    with engine.connect() as conn:
        results = hybrid_search(
            conn,
            user_id=DEFAULT_USER,
            query="transactional outbox",
            query_embedding=q_vec,
            pool_size=10,
            rrf_k=60,
        )

    assert len(results) >= 1
    top_row, top_score = results[0]
    assert "Transactional outbox" in str(top_row["text"])
    assert top_score > 0
