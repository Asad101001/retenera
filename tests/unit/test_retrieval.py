"""Unit tests for Phase 3 retrieval: RRF, abstention, and POST /query."""

from __future__ import annotations

from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from retenera_api.main import create_app
from retenera_api.retrieval import (
    QueryResponse,
    build_or_tsquery,
    query_to_hypothesis,
    reciprocal_rank_fusion,
)
from retenera_core.config import Settings

DOC_ID = UUID("11111111-1111-1111-1111-111111111111")
CHUNK_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
CHUNK_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
CHUNK_C = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")


class TestReciprocalRankFusion:
    def test_empty_lists(self) -> None:
        assert reciprocal_rank_fusion([], []) == []

    def test_item_in_both_lists_outranks_single_list_items(self) -> None:
        vec = [CHUNK_A, CHUNK_B]
        bm25 = [CHUNK_C, CHUNK_B]
        fused = reciprocal_rank_fusion(vec, bm25, k=60)
        assert fused[0][0] == CHUNK_B

    def test_rrf_scores_match_formula(self) -> None:
        fused = dict(reciprocal_rank_fusion([CHUNK_A, CHUNK_B], [CHUNK_A], k=60))
        expected_a = 1.0 / 61 + 1.0 / 61
        expected_b = 1.0 / 62
        assert abs(fused[CHUNK_A] - expected_a) < 1e-12
        assert abs(fused[CHUNK_B] - expected_b) < 1e-12


class TestRetrieveAndGround:
    def _client(self) -> TestClient:
        engine = MagicMock()
        redis = MagicMock()
        blob = MagicMock()
        app = create_app(
            engine=engine,
            redis_client=redis,
            blobstore=blob,
            settings=Settings(retrieval_entailment_threshold=0.5),
        )
        app.state.engine = engine
        return TestClient(app)

    def test_abstains_when_no_candidates(self) -> None:
        client = self._client()
        with (
            patch("retenera_api.retrieval._ml_embed", return_value=[0.1] * 384),
            patch("retenera_api.retrieval.hybrid_search", return_value=[]),
        ):
            resp = client.post("/query", json={"query": "What is the outbox?"})
        assert resp.status_code == 200
        body = QueryResponse.model_validate(resp.json())
        assert body.abstained is True
        assert body.abstention_reason == "no matching passages found"
        assert body.results == []

    def test_abstains_when_entailment_below_threshold(self) -> None:
        client = self._client()
        candidates = [
            (
                {
                    "id": uuid4(),
                    "document_id": DOC_ID,
                    "filename": "notes.pdf",
                    "seq": 0,
                    "page_num": 1,
                    "text": "Unrelated passage.",
                },
                0.03,
            )
        ]
        with (
            patch("retenera_api.retrieval._ml_embed", return_value=[0.1] * 384),
            patch("retenera_api.retrieval.hybrid_search", return_value=candidates),
            patch("retenera_api.retrieval._ml_rerank", return_value=[0.9]),
            patch("retenera_api.retrieval._ml_entail", return_value=[0.12]),
        ):
            resp = client.post("/query", json={"query": "Capital of Mars?"})
        assert resp.status_code == 200
        body = QueryResponse.model_validate(resp.json())
        assert body.abstained is True
        assert body.abstention_reason == "insufficient evidence entailment"
        assert abs(body.max_entailment_score - 0.12) < 1e-6

    def test_returns_grounded_citations_above_threshold(self) -> None:
        client = self._client()
        cid = uuid4()
        candidates = [
            (
                {
                    "id": cid,
                    "document_id": DOC_ID,
                    "filename": "lecture.pdf",
                    "seq": 0,
                    "page_num": 2,
                    "text": "The transactional outbox guarantees at-least-once delivery.",
                },
                0.032,
            )
        ]
        with (
            patch("retenera_api.retrieval._ml_embed", return_value=[0.1] * 384),
            patch("retenera_api.retrieval.hybrid_search", return_value=candidates),
            patch("retenera_api.retrieval._ml_rerank", return_value=[4.2]),
            patch("retenera_api.retrieval._ml_entail", return_value=[0.91]),
        ):
            resp = client.post("/query", json={"query": "How does the outbox work?"})
        assert resp.status_code == 200
        body = QueryResponse.model_validate(resp.json())
        assert body.abstained is False
        assert len(body.results) == 1
        assert body.results[0].chunk_id == cid
        assert body.results[0].page_num == 2
        assert abs(body.results[0].entailment_score - 0.91) < 1e-6

    def test_falls_back_to_lexical_when_ml_is_unavailable(self) -> None:
        import httpx

        client = self._client()
        cid = uuid4()
        fts_rows = [
            {
                "id": cid,
                "document_id": DOC_ID,
                "filename": "lecture.pdf",
                "seq": 0,
                "page_num": 1,
                "text": "HNSW indexing speeds up vector search.",
            }
        ]
        with (
            patch("retenera_api.retrieval._ml_embed", side_effect=httpx.ConnectError("ml down")),
            patch("retenera_api.retrieval.lexical_search", return_value=fts_rows),
        ):
            resp = client.post("/query", json={"query": "Why is HNSW indexing fast?"})
        assert resp.status_code == 200
        body = QueryResponse.model_validate(resp.json())
        assert body.degraded is True
        assert body.abstained is False
        assert len(body.results) == 1
        assert body.results[0].chunk_id == cid


def test_query_helpers() -> None:
    assert "outbox" in build_or_tsquery("How does the outbox work?")
    assert " | " in build_or_tsquery("HNSW cosine similarity")
    hyp = query_to_hypothesis("Why is HNSW useful?")
    assert hyp.startswith("This passage provides evidence to answer:")
    assert not hyp.endswith("?")
