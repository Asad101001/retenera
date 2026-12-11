"""Unit tests for Stage 4.2 (session completion invariants) & Stage 4.3 (causal attribution)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from retenera_agent.executors import _commit_schedule_session, commit_action, prepare_action
from retenera_api.main import create_app
from retenera_core.config import Settings
from retenera_learner.handler import within_attribution_window

USER_ID = UUID("00000000-0000-0000-0000-000000000001")


def _make_client(conn: MagicMock) -> TestClient:
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value = conn
    engine.begin.return_value.__exit__.return_value = False
    engine.connect.return_value.__enter__.return_value = conn
    engine.connect.return_value.__exit__.return_value = False
    app = create_app(
        engine=engine,
        redis_client=MagicMock(),
        blobstore=MagicMock(),
        settings=Settings(default_user_id=USER_ID),
    )
    app.state.engine = engine
    app.state.settings = Settings(default_user_id=USER_ID)
    app.state.clock = lambda: datetime(2026, 12, 11, 18, 0, tzinfo=UTC)
    return TestClient(app)


def test_complete_session_rejects_unanswered_items_with_409() -> None:
    sid = uuid4()
    conn = MagicMock()
    sess_res = MagicMock()
    sess_res.one_or_none.return_value = SimpleNamespace(id=sid, status="in_progress")
    counts_res = MagicMock()
    counts_res.one.return_value = SimpleNamespace(total_items=3, answered_items=1)
    conn.execute.side_effect = [sess_res, counts_res]

    client = _make_client(conn)
    resp = client.post(f"/agent/sessions/{sid}/complete")
    assert resp.status_code == 409
    assert "2 of 3 item(s) unanswered" in resp.json()["detail"]


def test_complete_session_rejects_empty_zero_item_session_with_409() -> None:
    sid = uuid4()
    conn = MagicMock()
    sess_res = MagicMock()
    sess_res.one_or_none.return_value = SimpleNamespace(id=sid, status="scheduled")
    counts_res = MagicMock()
    counts_res.one.return_value = SimpleNamespace(total_items=0, answered_items=0)
    conn.execute.side_effect = [sess_res, counts_res]

    client = _make_client(conn)
    resp = client.post(f"/agent/sessions/{sid}/complete")
    assert resp.status_code == 409
    assert "no assigned items" in resp.json()["detail"]


def test_complete_session_succeeds_when_all_items_answered() -> None:
    sid = uuid4()
    conn = MagicMock()
    sess_res = MagicMock()
    sess_res.one_or_none.return_value = SimpleNamespace(id=sid, status="in_progress")
    counts_res = MagicMock()
    counts_res.one.return_value = SimpleNamespace(total_items=2, answered_items=2)
    upd_res = MagicMock()
    upd_res.one.return_value = SimpleNamespace(id=sid, status="completed")
    conn.execute.side_effect = [sess_res, counts_res, upd_res]

    client = _make_client(conn)
    resp = client.post(f"/agent/sessions/{sid}/complete")
    assert resp.status_code == 200
    assert resp.json() == {"session_id": str(sid), "status": "completed"}


def test_complete_session_is_idempotent_when_already_completed() -> None:
    sid = uuid4()
    conn = MagicMock()
    sess_res = MagicMock()
    sess_res.one_or_none.return_value = SimpleNamespace(id=sid, status="completed")
    conn.execute.return_value = sess_res

    client = _make_client(conn)
    resp = client.post(f"/agent/sessions/{sid}/complete")
    assert resp.status_code == 200
    assert resp.json() == {"session_id": str(sid), "status": "completed"}


def test_commit_schedule_session_refuses_zero_questions() -> None:
    conn = MagicMock()
    empty_res = MagicMock()
    empty_res.all.return_value = []
    conn.execute.return_value = empty_res

    with pytest.raises(ValueError, match="no questions"):
        _commit_schedule_session(
            conn,
            user_id=USER_ID,
            run_id=uuid4(),
            action_id=uuid4(),
            payload={"concept_id": str(uuid4()), "due_questions": 4},
        )


def test_commit_action_links_session_id_and_question_id_on_outcomes() -> None:
    cid = uuid4()
    sid = uuid4()
    qid = uuid4()
    conn = MagicMock()

    # schedule_session branch
    m_res = MagicMock()
    m_res.one_or_none.return_value = SimpleNamespace(mastery=0.3)
    q_res = MagicMock()
    q_res.all.return_value = [SimpleNamespace(id=qid)]
    s_res = MagicMock()
    s_res.scalar_one.return_value = sid
    conn.execute.side_effect = [m_res, q_res, s_res, MagicMock(), MagicMock()]

    prep = prepare_action(
        conn,
        user_id=USER_ID,
        action_id=uuid4(),
        action_type="schedule_session",
        payload={"concept_id": str(cid), "due_questions": 1},
    )
    commit_action(conn, user_id=USER_ID, run_id=uuid4(), action_id=uuid4(), prep=prep)
    outcome_params = conn.execute.call_args_list[-1].args[1]
    assert outcome_params["sid"] == sid
    assert outcome_params["qid"] is None


def test_within_attribution_window_boundary() -> None:
    t0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    assert within_attribution_window(t0, t0 + timedelta(days=14)) is True
    assert within_attribution_window(t0, t0 + timedelta(days=14, seconds=1)) is False
