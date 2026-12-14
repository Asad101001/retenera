"""Integration tests for Stage 4.2 (session completion invariants) & Stage 4.3 (attribution)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import redis as redis_lib
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError

from retenera_agent.executors import execute_action
from retenera_api.main import create_app
from retenera_core.blobstore import FilesystemBlobStore
from retenera_core.config import Settings
from retenera_core.events import AttemptSubmitted, make_event
from retenera_learner.handler import LearnerHandler

USER = UUID("00000000-0000-0000-0000-000000000001")


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(
    clean: None,
    engine: Engine,
    redis_client: redis_lib.Redis[str],
    blobstore: FilesystemBlobStore,
    clock: Clock,
) -> Iterator[TestClient]:
    app = create_app(
        engine=engine,
        redis_client=redis_client,
        blobstore=blobstore,
        settings=Settings(default_user_id=USER),
    )
    app.state.clock = clock
    with TestClient(app) as c:
        yield c


def _seed_concept_with_questions(engine: Engine, count: int = 2) -> tuple[UUID, list[UUID]]:
    with engine.begin() as conn:
        concept_name = f"Concept-{uuid4().hex[:6]}"
        cid = conn.execute(
            text(
                "insert into concepts (user_id, name, summary) "
                "values (:u, :n, :summary) returning id"
            ),
            {
                "u": USER,
                "n": concept_name,
                "summary": f"{concept_name} appears in the source material for review.",
            },
        ).scalar_one()
        qids = [
            conn.execute(
                text(
                    "insert into questions (user_id, concept_id, prompt, answer, grounded) "
                    "values (:u, :c, :p, 'A', true) returning id"
                ),
                {"u": USER, "c": cid, "p": f"Q-{i}"},
            ).scalar_one()
            for i in range(count)
        ]
    return cid, qids


def _create_run_and_action(
    engine: Engine, action_type: str, candidate_key: str, payload_json: str
) -> tuple[UUID, UUID]:
    run_id = uuid4()
    action_id = uuid4()
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into agent_runs (id, user_id, mode, status, idempotency_key) "
                "values (:r, :u, 'proactive', 'running', :k)"
            ),
            {"r": run_id, "u": USER, "k": f"run-{run_id}"},
        )
        conn.execute(
            text(
                "insert into proposed_actions "
                "(id, run_id, user_id, candidate_key, action_type, payload, "
                "tier, status, idempotency_key) "
                "values (:a, :r, :u, :ck, :at, cast(:p as jsonb), 1, 'approved', :ik)"
            ),
            {
                "a": action_id,
                "r": run_id,
                "u": USER,
                "ck": candidate_key,
                "at": action_type,
                "p": payload_json,
                "ik": f"act-{action_id}",
            },
        )
    return run_id, action_id


def _apply_attempt_event(
    engine: Engine,
    *,
    attempt_id: UUID,
    question_id: UUID,
    concept_id: UUID,
    grade: int,
    session_id: UUID | None,
    answered_at: datetime,
) -> None:
    with engine.begin() as conn:
        ev = make_event(
            AttemptSubmitted(
                attempt_id=attempt_id,
                question_id=question_id,
                concept_id=concept_id,
                grade=grade,
                session_id=session_id,
                answered_at=answered_at,
            ),
            user_id=USER,
        )
        LearnerHandler().on_attempt_submitted(conn, ev)


def test_legacy_session_with_unverified_questions_is_blocked_and_cancellable(
    client: TestClient, engine: Engine
) -> None:
    concept_id, _ = _seed_concept_with_questions(engine, count=1)
    with engine.begin() as conn:
        question_id = conn.execute(
            text(
                "insert into questions (user_id, concept_id, prompt, answer) "
                "values (:u, :c, 'Legacy unverified question', 'Legacy answer') returning id"
            ),
            {"u": USER, "c": concept_id},
        ).scalar_one()
        session_id = conn.execute(
            text(
                "insert into study_sessions "
                "(user_id, concept_id, due_questions, scheduled_for, status) "
                "values (:u, :c, 1, now(), 'scheduled') returning id"
            ),
            {"u": USER, "c": concept_id},
        ).scalar_one()
        conn.execute(
            text(
                "insert into study_session_items (session_id, question_id, seq) "
                "values (:s, :q, 0)"
            ),
            {"s": session_id, "q": question_id},
        )

    due = client.get("/due", params={"session_id": str(session_id)})
    assert due.status_code == 409
    assert "unverified legacy question" in due.json()["detail"]

    cancelled = client.post(f"/agent/sessions/{session_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"


def test_session_completion_invariants_enforced_at_api_and_db(
    client: TestClient, engine: Engine
) -> None:
    cid, (q1, q2) = _seed_concept_with_questions(engine, 2)
    run_id, action_id = _create_run_and_action(
        engine,
        "schedule_session",
        f"session:{cid}",
        f'{{"concept_id": "{cid}", "due_questions": 2}}',
    )
    with engine.begin() as conn:
        res = execute_action(
            conn,
            user_id=USER,
            run_id=run_id,
            action_id=action_id,
            action_type="schedule_session",
            payload={"concept_id": str(cid), "due_questions": 2},
        )
    sid = UUID(res["session_id"])

    # 1. Cannot complete when 0 of 2 items are answered
    assert client.post(f"/agent/sessions/{sid}/complete").status_code == 409

    # 2. DB trigger also blocks raw SQL completion while unanswered items remain
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(
            text("update study_sessions set status = 'completed' where id = :sid"),
            {"sid": sid},
        )

    # 3. Answer 1 of 2 items -> still 409 on /complete; duplicate question in same session -> 409
    r1 = client.post("/attempts", json={"question_id": str(q1), "grade": 4, "session_id": str(sid)})
    assert r1.status_code == 202
    assert client.post(f"/agent/sessions/{sid}/complete").status_code == 409
    dup_q = client.post(
        "/attempts", json={"question_id": str(q1), "grade": 5, "session_id": str(sid)}
    )
    assert dup_q.status_code == 409

    # 4. Answer 2 of 2 items -> auto-completes, and /complete is idempotent 200
    r2 = client.post("/attempts", json={"question_id": str(q2), "grade": 5, "session_id": str(sid)})
    assert r2.status_code == 202
    assert client.get(f"/agent/sessions/{sid}").json()["status"] == "completed"
    assert client.post(f"/agent/sessions/{sid}/complete").status_code == 200


def test_schedule_session_attribution_requires_completing_that_session(
    client: TestClient, engine: Engine, clock: Clock
) -> None:
    cid, (q1, q2) = _seed_concept_with_questions(engine, 2)
    run_id, action_id = _create_run_and_action(
        engine,
        "schedule_session",
        f"session:{cid}",
        f'{{"concept_id": "{cid}", "due_questions": 2}}',
    )
    with engine.begin() as conn:
        res = execute_action(
            conn,
            user_id=USER,
            run_id=run_id,
            action_id=action_id,
            action_type="schedule_session",
            payload={"concept_id": str(cid), "due_questions": 2},
        )
    sid = UUID(res["session_id"])
    base = datetime.now(UTC)

    # 1. Ordinary review outside the session must NOT falsely credit schedule_session
    clock.now = base + timedelta(minutes=5)
    a_free = client.post("/attempts", json={"question_id": str(q1), "grade": 5}).json()[
        "attempt_id"
    ]
    _apply_attempt_event(
        engine,
        attempt_id=UUID(a_free),
        question_id=q1,
        concept_id=cid,
        grade=5,
        session_id=None,
        answered_at=clock.now,
    )
    outcomes = client.get("/agent/outcomes").json()
    assert len(outcomes) == 1
    assert outcomes[0]["measured_at"] is None
    assert outcomes[0]["session_id"] == str(sid)

    # 2. Answering item 1 of 2 inside the session must NOT prematurely measure the session
    clock.now = base + timedelta(minutes=10)
    a1 = client.post(
        "/attempts", json={"question_id": str(q1), "grade": 4, "session_id": str(sid)}
    ).json()["attempt_id"]
    _apply_attempt_event(
        engine,
        attempt_id=UUID(a1),
        question_id=q1,
        concept_id=cid,
        grade=4,
        session_id=sid,
        answered_at=clock.now,
    )
    assert client.get("/agent/outcomes").json()[0]["measured_at"] is None

    # 3. Answering item 2 of 2 completes the session and credits schedule_session
    clock.now = base + timedelta(minutes=15)
    a2 = client.post(
        "/attempts", json={"question_id": str(q2), "grade": 5, "session_id": str(sid)}
    ).json()["attempt_id"]
    _apply_attempt_event(
        engine,
        attempt_id=UUID(a2),
        question_id=q2,
        concept_id=cid,
        grade=5,
        session_id=sid,
        answered_at=clock.now,
    )
    done = client.get("/agent/outcomes").json()[0]
    assert done["measured_at"] is not None
    assert done["attribution_type"] == "session_completed"
    assert done["attributed_attempt_id"] == a2
    assert done["delta_mastery"] > 0

    with engine.connect() as conn:
        stats = conn.execute(
            text(
                "select measured, improved from strategy_stats "
                "where user_id = :u and strategy = 'schedule_session'"
            ),
            {"u": USER},
        ).one()
    assert (stats.measured, stats.improved) == (1, 1)


def test_generate_quiz_attribution_requires_attempting_generated_question(
    client: TestClient, engine: Engine, clock: Clock
) -> None:
    cid, (existing_q,) = _seed_concept_with_questions(engine, 1)
    run_id, action_id = _create_run_and_action(
        engine, "generate_quiz", f"quiz:{cid}", f'{{"concept_id": "{cid}"}}'
    )
    with engine.begin() as conn:
        res = execute_action(
            conn,
            user_id=USER,
            run_id=run_id,
            action_id=action_id,
            action_type="generate_quiz",
            payload={"concept_id": str(cid)},
        )
    generated_q = UUID(res["question_id"])
    with engine.connect() as conn:
        grounded_row = conn.execute(
            text("select grounded, grounding_detail, prompt, answer from questions where id = :q"),
            {"q": generated_q},
        ).one()
    assert grounded_row.grounded is True
    assert grounded_row.grounding_detail.startswith("deterministic_cloze:")
    assert "_____" in grounded_row.prompt
    assert grounded_row.answer == "Concept" or grounded_row.answer.startswith("Concept-")
    base = datetime.now(UTC)

    # 1. Answering the pre-existing question must NOT credit generate_quiz
    clock.now = base + timedelta(minutes=5)
    a_old = client.post("/attempts", json={"question_id": str(existing_q), "grade": 5}).json()[
        "attempt_id"
    ]
    _apply_attempt_event(
        engine,
        attempt_id=UUID(a_old),
        question_id=existing_q,
        concept_id=cid,
        grade=5,
        session_id=None,
        answered_at=clock.now,
    )
    assert client.get("/agent/outcomes").json()[0]["measured_at"] is None

    # 2. Answering the generated question credits generate_quiz
    clock.now = base + timedelta(minutes=10)
    a_gen = client.post("/attempts", json={"question_id": str(generated_q), "grade": 5}).json()[
        "attempt_id"
    ]
    _apply_attempt_event(
        engine,
        attempt_id=UUID(a_gen),
        question_id=generated_q,
        concept_id=cid,
        grade=5,
        session_id=None,
        answered_at=clock.now,
    )
    done = client.get("/agent/outcomes").json()[0]
    assert done["attribution_type"] == "generated_question"
    assert done["attributed_attempt_id"] == a_gen


def test_pre_intervention_attempt_is_never_attributed_to_future_intervention(
    client: TestClient, engine: Engine, clock: Clock
) -> None:
    cid, (q1,) = _seed_concept_with_questions(engine, 1)
    t0 = datetime.now(UTC)
    clock.now = t0
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into intervention_outcomes "
                "(user_id, strategy, concept_id, mastery_before, created_at) "
                "values (:u, 'review_concept', :c, 0.0, :created)"
            ),
            {"u": USER, "c": cid, "created": t0 + timedelta(hours=1)},
        )

    a_early = client.post("/attempts", json={"question_id": str(q1), "grade": 5}).json()[
        "attempt_id"
    ]
    _apply_attempt_event(
        engine,
        attempt_id=UUID(a_early),
        question_id=q1,
        concept_id=cid,
        grade=5,
        session_id=None,
        answered_at=t0,
    )
    assert client.get("/agent/outcomes").json()[0]["measured_at"] is None


def test_session_attribution_waits_for_the_actual_completing_attempt(
    client: TestClient, engine: Engine, clock: Clock
) -> None:
    """Worker lag must not let an earlier attempt claim a completed session."""
    cid, (q1, q2) = _seed_concept_with_questions(engine, 2)
    run_id, action_id = _create_run_and_action(
        engine,
        "schedule_session",
        f"session:{cid}",
        f'{{"concept_id": "{cid}", "due_questions": 2}}',
    )
    with engine.begin() as conn:
        result = execute_action(
            conn,
            user_id=USER,
            run_id=run_id,
            action_id=action_id,
            action_type="schedule_session",
            payload={"concept_id": str(cid), "due_questions": 2},
        )
    sid = UUID(result["session_id"])
    base = datetime.now(UTC)

    # Submit both attempts before processing either event, simulating a lagging worker.
    clock.now = base + timedelta(minutes=1)
    first = client.post(
        "/attempts", json={"question_id": str(q1), "grade": 4, "session_id": str(sid)}
    ).json()["attempt_id"]
    clock.now = base + timedelta(minutes=2)
    final = client.post(
        "/attempts", json={"question_id": str(q2), "grade": 5, "session_id": str(sid)}
    ).json()["attempt_id"]

    with engine.connect() as conn:
        completion = conn.execute(
            text("select status, completed_by_attempt_id from study_sessions where id = :sid"),
            {"sid": sid},
        ).one()
    assert completion.status == "completed"
    assert str(completion.completed_by_attempt_id) == final

    # The earlier event arrives after the session has already become completed.
    _apply_attempt_event(
        engine,
        attempt_id=UUID(first),
        question_id=q1,
        concept_id=cid,
        grade=4,
        session_id=sid,
        answered_at=base + timedelta(minutes=1),
    )
    outcome = client.get("/agent/outcomes").json()[0]
    assert outcome["measured_at"] is None

    # Only the attempt that actually completed the session may measure it.
    _apply_attempt_event(
        engine,
        attempt_id=UUID(final),
        question_id=q2,
        concept_id=cid,
        grade=5,
        session_id=sid,
        answered_at=base + timedelta(minutes=2),
    )
    outcome = client.get("/agent/outcomes").json()[0]
    assert outcome["measured_at"] is not None
    assert outcome["attribution_type"] == "session_completed"
    assert outcome["attributed_attempt_id"] == final


def test_legacy_completed_session_falls_back_to_latest_fully_answered_attempt(
    client: TestClient, engine: Engine, clock: Clock
) -> None:
    """Pre-0014 completed sessions can still attribute delayed attempt events safely."""
    cid, (q1, q2) = _seed_concept_with_questions(engine, 2)
    run_id, action_id = _create_run_and_action(
        engine,
        "schedule_session",
        f"session:{cid}",
        f'{{"concept_id": "{cid}", "due_questions": 2}}',
    )
    with engine.begin() as conn:
        result = execute_action(
            conn,
            user_id=USER,
            run_id=run_id,
            action_id=action_id,
            action_type="schedule_session",
            payload={"concept_id": str(cid), "due_questions": 2},
        )
    sid = UUID(result["session_id"])
    base = datetime.now(UTC)

    clock.now = base + timedelta(minutes=1)
    first = client.post(
        "/attempts", json={"question_id": str(q1), "grade": 4, "session_id": str(sid)}
    ).json()["attempt_id"]
    clock.now = base + timedelta(minutes=2)
    final = client.post(
        "/attempts", json={"question_id": str(q2), "grade": 5, "session_id": str(sid)}
    ).json()["attempt_id"]

    # Simulate a completed row created before migration 0014 added this column.
    with engine.begin() as conn:
        conn.execute(
            text("update study_sessions set completed_by_attempt_id = null where id = :sid"),
            {"sid": sid},
        )

    _apply_attempt_event(
        engine,
        attempt_id=UUID(first),
        question_id=q1,
        concept_id=cid,
        grade=4,
        session_id=sid,
        answered_at=base + timedelta(minutes=1),
    )
    outcome = client.get("/agent/outcomes").json()[0]
    assert outcome["measured_at"] is None

    _apply_attempt_event(
        engine,
        attempt_id=UUID(final),
        question_id=q2,
        concept_id=cid,
        grade=5,
        session_id=sid,
        answered_at=base + timedelta(minutes=2),
    )
    outcome = client.get("/agent/outcomes").json()[0]
    assert outcome["measured_at"] is not None
    assert outcome["attribution_type"] == "session_completed"
    assert outcome["attributed_attempt_id"] == final


def test_attempt_idempotency_rejects_changed_grade_or_latency(
    client: TestClient, engine: Engine
) -> None:
    _, (question_id,) = _seed_concept_with_questions(engine, 1)
    attempt_id = uuid4()
    payload = {
        "attempt_id": str(attempt_id),
        "question_id": str(question_id),
        "grade": 4,
        "latency_ms": 1200,
    }
    first = client.post("/attempts", json=payload)
    assert first.status_code == 202
    assert first.json()["duplicate"] is False

    duplicate = client.post("/attempts", json=payload)
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True

    changed_grade = client.post("/attempts", json={**payload, "grade": 5})
    assert changed_grade.status_code == 409

    changed_latency = client.post("/attempts", json={**payload, "latency_ms": 1800})
    assert changed_latency.status_code == 409

    with engine.connect() as conn:
        rows = conn.execute(
            text("select count(*) from attempts where id = :id"), {"id": attempt_id}
        ).scalar_one()
    assert rows == 1


def test_exact_attempt_replay_remains_idempotent_after_session_completion(
    client: TestClient, engine: Engine
) -> None:
    cid, (q1, q2) = _seed_concept_with_questions(engine, 2)
    run_id, action_id = _create_run_and_action(
        engine,
        "schedule_session",
        f"session:{cid}",
        f'{{"concept_id": "{cid}", "due_questions": 2}}',
    )
    with engine.begin() as conn:
        result = execute_action(
            conn,
            user_id=USER,
            run_id=run_id,
            action_id=action_id,
            action_type="schedule_session",
            payload={"concept_id": str(cid), "due_questions": 2},
        )
    sid = UUID(result["session_id"])
    first_id = uuid4()
    completing_id = uuid4()

    first = client.post(
        "/attempts",
        json={
            "attempt_id": str(first_id),
            "question_id": str(q1),
            "grade": 4,
            "session_id": str(sid),
        },
    )
    assert first.status_code == 202

    completing_payload = {
        "attempt_id": str(completing_id),
        "question_id": str(q2),
        "grade": 5,
        "session_id": str(sid),
    }
    completing = client.post("/attempts", json=completing_payload)
    assert completing.status_code == 202
    assert client.get(f"/agent/sessions/{sid}").json()["status"] == "completed"

    replay = client.post("/attempts", json=completing_payload)
    assert replay.status_code == 200
    assert replay.json() == {"attempt_id": str(completing_id), "duplicate": True}
    assert (
        client.post(
            "/attempts",
            json={**completing_payload, "grade": 3},
        ).status_code
        == 409
    )

    with engine.connect() as conn:
        assert (
            conn.execute(
                text("select count(*) from attempts where session_id = :sid"),
                {"sid": sid},
            ).scalar_one()
            == 2
        )
