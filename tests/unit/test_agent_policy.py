"""Unit tests for Phase 6A agent policy, idempotency, and approval gating."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from retenera_api.agent import generate_candidates
from retenera_api.main import create_app
from retenera_core.config import Settings

USER_ID = UUID("00000000-0000-0000-0000-000000000001")


def _make_app_client(conn: MagicMock) -> TestClient:
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value = conn
    engine.begin.return_value.__exit__.return_value = False
    engine.connect.return_value.__enter__.return_value = conn
    engine.connect.return_value.__exit__.return_value = False
    settings = Settings(default_user_id=USER_ID, internal_api_token="test-internal-token")
    app = create_app(
        engine=engine,
        redis_client=MagicMock(),
        blobstore=MagicMock(),
        settings=settings,
    )
    app.state.engine = engine
    app.state.settings = settings
    app.state.clock = lambda: datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    return TestClient(app)


def test_generate_candidates_scopes_due_query_to_user_and_orders_deterministically() -> None:
    cid1, cid2 = uuid4(), uuid4()
    conn = MagicMock()
    strat_res = MagicMock()
    strat_res.all.return_value = []
    weak_res = MagicMock()
    weak_res.all.return_value = [SimpleNamespace(id=cid1, name="Outbox", mastery=0.2, attempts=2)]
    due_res = MagicMock()
    due_res.all.return_value = [
        SimpleNamespace(concept_id=cid2, name="HNSW", due_count=4),
    ]
    missing_res = MagicMock()
    missing_res.all.return_value = []
    empty_rej = MagicMock()
    empty_rej.all.return_value = []
    conn.execute.side_effect = [strat_res, weak_res, due_res, missing_res, empty_rej]

    cands = generate_candidates(conn, USER_ID, datetime(2026, 12, 4, 12, 0, tzinfo=UTC))
    assert len(cands) == 2
    assert {c.tier for c in cands} == {0, 1}
    due_sql = str(conn.execute.call_args_list[2].args[0])
    assert "q.user_id = :u" in due_sql
    assert "c.user_id = :u" in due_sql


def test_conversational_run_proposes_request_material_when_no_concept_matches() -> None:
    conn = MagicMock()
    empty = MagicMock()
    empty.all.return_value = []
    conn.execute.side_effect = [empty, empty, empty, empty, empty, empty]
    cands = generate_candidates(
        conn,
        USER_ID,
        datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
        request_text="Teach me Raft consensus",
        mode="conversational",
    )
    assert len(cands) == 1
    assert cands[0].action_type == "request_material"
    assert "Raft consensus" in cands[0].payload["topic"]


def test_conversational_run_does_not_request_material_for_known_mastered_concept() -> None:
    conn = MagicMock()
    empty = MagicMock()
    empty.all.return_value = []
    known = MagicMock()
    known.all.return_value = [SimpleNamespace(id=uuid4(), name="HNSW Index")]
    conn.execute.side_effect = [empty, empty, empty, empty, known]
    cands = generate_candidates(
        conn,
        USER_ID,
        datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
        request_text="Explain HNSW indexing",
        mode="conversational",
    )
    assert all(c.action_type != "request_material" for c in cands)


def test_idempotency_key_with_different_payload_returns_409() -> None:
    conn = MagicMock()
    existing_row = SimpleNamespace(
        id=uuid4(),
        status="planned",
        input={
            "mode": "proactive",
            "request": "",
            "available_minutes": 30,
            "idempotency_key": "run-key-123",
        },
        plan=[],
    )
    existing_res = MagicMock()
    existing_res.one_or_none.return_value = existing_row
    conn.execute.side_effect = [MagicMock(), existing_res]

    client = _make_app_client(conn)
    resp = client.post(
        "/agent/runs",
        json={"mode": "proactive", "available_minutes": 60, "idempotency_key": "run-key-123"},
    )
    assert resp.status_code == 409


def test_idempotency_key_with_matching_payload_returns_duplicate() -> None:
    conn = MagicMock()
    run_id = uuid4()
    payload = {
        "mode": "proactive",
        "request": "",
        "available_minutes": 30,
        "idempotency_key": "run-key-123",
    }
    existing_row = SimpleNamespace(id=run_id, status="planned", input=payload, plan=[])
    existing_res = MagicMock()
    existing_res.one_or_none.return_value = existing_row
    conn.execute.side_effect = [MagicMock(), existing_res]

    client = _make_app_client(conn)
    resp = client.post("/agent/runs", json=payload)
    assert resp.status_code == 202
    assert resp.json()["duplicate"] is True
    assert resp.json()["run_id"] == str(run_id)


def test_tier0_action_cannot_be_decided_by_human() -> None:
    conn = MagicMock()
    row = SimpleNamespace(
        id=uuid4(),
        run_id=uuid4(),
        tier=0,
        status="approved",
        action_type="review_concept",
    )
    res = MagicMock()
    res.one_or_none.return_value = row
    conn.execute.return_value = res

    client = _make_app_client(conn)
    denied = client.post(f"/agent/actions/{row.id}/decision", json={"decision": "approve"})
    assert denied.status_code == 401

    resp = client.post(
        f"/agent/actions/{row.id}/decision",
        json={"decision": "approve"},
        headers={"x-retenera-internal-token": "test-internal-token"},
    )
    assert resp.status_code == 409
