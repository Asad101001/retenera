from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import redis as redis_lib
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from retenera_api.main import create_app
from retenera_core.blobstore import FilesystemBlobStore
from retenera_core.config import Settings
from retenera_core.learning.store import rebuild_user
from retenera_core.streams import StreamConsumer
from retenera_learner.handler import LearnerHandler
from retenera_relay.relay import Relay

USER = UUID("00000000-0000-0000-0000-000000000001")
TOKEN = "test-internal-token"
T0 = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(
    clean: None,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    blobstore: FilesystemBlobStore,
    clock: Clock,
) -> Iterator[TestClient]:
    app = create_app(
        engine=engine,
        redis_client=redis_client,
        blobstore=blobstore,
        settings=Settings(internal_api_token=TOKEN, new_cards_per_request=5),
    )
    app.state.clock = clock
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def learner(engine: Engine, redis_client: "redis_lib.Redis[str]") -> StreamConsumer:
    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=engine,
        stream="events.attempt",
        group="learner",
        consumer="test-learner",
        handlers={"attempt.submitted": LearnerHandler().on_attempt_submitted},
        claim_idle_ms=0,
    )
    consumer.ensure_group()
    return consumer


def _seed(engine: Engine, concepts: int = 2, questions_each: int = 2) -> list[UUID]:
    ids: list[UUID] = []
    with engine.begin() as conn:
        for c in range(concepts):
            concept_id = conn.execute(
                text("insert into concepts (user_id, name) values (:u, :n) returning id"),
                {"u": USER, "n": f"Concept {c}"},
            ).scalar_one()
            for q in range(questions_each):
                ids.append(
                    conn.execute(
                        text(
                            "insert into questions (user_id, concept_id, prompt, answer, grounded) "
                            "values (:u, :c, :p, :a, true) returning id"
                        ),
                        {"u": USER, "c": concept_id, "p": f"Q{c}.{q}", "a": f"A{c}.{q}"},
                    ).scalar_one()
                )
    return ids


def _scalar(engine: Engine, sql: str, **params: Any) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar()


def _drain(engine: Engine, redis_client: "redis_lib.Redis[str]", learner: StreamConsumer) -> None:
    relay = Relay(engine, redis_client)
    for _ in range(3):
        relay.publish_batch()
        learner.run_once(block=False)


def _answer(client: TestClient, question_id: UUID, grade: int, **extra: Any) -> Any:
    return client.post("/attempts", json={"question_id": str(question_id), "grade": grade, **extra})


def _internal() -> dict[str, str]:
    return {"x-retenera-internal-token": TOKEN}


def _tick(client: TestClient, name: str, key: str) -> Any:
    return client.post(f"/internal/ticks/{name}", json={"key": key}, headers=_internal())


def test_api_readiness_reports_database_and_redis_health(client: TestClient) -> None:
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json()["postgres"] == "ok"
    assert response.json()["redis"] == "ok"


def test_new_questions_are_offered_up_to_the_new_card_limit(
    client: TestClient, engine: Engine
) -> None:
    _seed(engine, concepts=3, questions_each=4)
    due = client.get("/due", params={"limit": 20}).json()
    assert len(due) == 5
    assert all(item["is_new"] for item in due)
    assert len(client.get("/due", params={"limit": 20, "max_new": 8}).json()) == 8
    assert client.get("/due", params={"limit": 20, "max_new": 0}).json() == []


def test_unverified_questions_are_excluded_from_reviews_and_counts(
    client: TestClient, engine: Engine
) -> None:
    first, second = _seed(engine, concepts=1, questions_each=2)
    with engine.begin() as conn:
        concept_id = conn.execute(
            text("select concept_id from questions where id = :q"), {"q": first}
        ).scalar_one()
        unverified = conn.execute(
            text(
                "insert into questions (user_id, concept_id, prompt, answer) "
                "values (:u, :c, 'Unsupported question', 'Unsupported answer') returning id"
            ),
            {"u": USER, "c": concept_id},
        ).scalar_one()

    due = client.get("/due", params={"limit": 10}).json()
    assert {item["question_id"] for item in due} == {str(first), str(second)}
    assert str(unverified) not in {item["question_id"] for item in due}
    assert client.get("/summary").json()["new_available"] == 2
    assert _answer(client, unverified, 5).status_code == 404
    visible_questions = client.get(f"/concepts/{concept_id}/questions").json()
    assert {item["id"] for item in visible_questions} == {str(first), str(second)}


def test_attempt_updates_schedule_and_mastery_through_the_learner(
    client: TestClient,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    learner: StreamConsumer,
) -> None:
    question = _seed(engine, 1, 1)[0]
    response = _answer(client, question, 5)
    assert response.status_code == 202
    assert _scalar(engine, "select count(*) from question_schedule") == 0

    _drain(engine, redis_client, learner)

    assert _scalar(engine, "select interval_days from question_schedule") == 1
    assert _scalar(engine, "select attempt_count from learner_state") == 1
    assert _scalar(engine, "select mastery from learner_state") == pytest.approx(1.0)
    assert _scalar(engine, "select count(*) from outbox where event_type = 'mastery.updated'") == 1
    assert client.get("/due").json() == []


def test_failed_question_comes_back_and_ranks_before_new_cards(
    client: TestClient,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    learner: StreamConsumer,
    clock: Clock,
) -> None:
    first, second, third = _seed(engine, 1, 3)
    _answer(client, first, 1)
    _drain(engine, redis_client, learner)
    clock.now = T0 + timedelta(days=1, minutes=1)
    due = client.get("/due", params={"limit": 5}).json()
    assert due[0]["question_id"] == str(first)
    assert not due[0]["is_new"]
    assert {d["question_id"] for d in due[1:]} == {str(second), str(third)}
    assert all(d["is_new"] for d in due[1:])


def test_duplicate_attempt_id_is_idempotent(client: TestClient, engine: Engine) -> None:
    question = _seed(engine, 1, 1)[0]
    attempt_id = str(uuid4())
    first = _answer(client, question, 4, attempt_id=attempt_id)
    second = _answer(client, question, 4, attempt_id=attempt_id)
    assert first.status_code == 202 and first.json()["duplicate"] is False
    assert second.status_code == 200 and second.json()["duplicate"] is True
    assert _scalar(engine, "select count(*) from attempts") == 1
    assert (
        _scalar(engine, "select count(*) from outbox where event_type = 'attempt.submitted'") == 1
    )


def test_reused_attempt_id_for_another_question_conflicts(
    client: TestClient, engine: Engine
) -> None:
    a, b = _seed(engine, 1, 2)
    attempt_id = str(uuid4())
    _answer(client, a, 4, attempt_id=attempt_id)
    assert _answer(client, b, 4, attempt_id=attempt_id).status_code == 409


def test_unknown_question_and_bad_grade_are_rejected(client: TestClient, engine: Engine) -> None:
    assert _answer(client, uuid4(), 3).status_code == 404
    question = _seed(engine, 1, 1)[0]
    assert _answer(client, question, 9).status_code == 422


def test_redelivered_attempt_event_changes_nothing(
    client: TestClient,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    learner: StreamConsumer,
) -> None:
    question = _seed(engine, 1, 1)[0]
    _answer(client, question, 4)
    Relay(engine, redis_client).publish_batch()
    raw = redis_client.xrange("events.attempt")[0][1]["event"]
    learner.run_once(block=False)
    before = _scalar(
        engine, "select (ease, interval_days, repetitions)::text from question_schedule"
    )
    redis_client.xadd("events.attempt", {"event": raw})
    learner.run_once(block=False)
    after = _scalar(
        engine, "select (ease, interval_days, repetitions)::text from question_schedule"
    )
    assert before == after
    assert _scalar(engine, "select count(*) from outbox where event_type = 'mastery.updated'") == 1


def test_state_is_independent_of_event_arrival_order(
    client: TestClient,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    learner: StreamConsumer,
    clock: Clock,
) -> None:
    question = _seed(engine, 1, 1)[0]
    for step, grade in enumerate([2, 4, 5, 3]):
        clock.now = T0 + timedelta(days=step)
        _answer(client, question, grade)
    Relay(engine, redis_client).publish_batch()
    entries = redis_client.xrange("events.attempt")
    redis_client.delete("events.attempt")
    for _, fields in reversed(entries):
        redis_client.xadd("events.attempt", {"event": fields["event"]})
    redis_client.xgroup_destroy("events.attempt", "learner")
    learner.ensure_group()
    learner.run_once(block=False)
    incremental = _scalar(
        engine, "select (ease, interval_days, repetitions, lapses)::text from question_schedule"
    )
    with engine.begin() as conn:
        conn.execute(text("delete from question_schedule"))
        conn.execute(text("delete from learner_state"))
        rebuild_user(conn, USER)
    rebuilt = _scalar(
        engine, "select (ease, interval_days, repetitions, lapses)::text from question_schedule"
    )
    assert incremental == rebuilt
    assert _scalar(engine, "select attempt_count from learner_state") == 4


def test_mastery_endpoint_lists_weakest_first_and_decays(
    client: TestClient,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    learner: StreamConsumer,
    clock: Clock,
) -> None:
    strong_q, weak_q = _seed(engine, 2, 1)
    _answer(client, strong_q, 5)
    _answer(client, weak_q, 1)
    _drain(engine, redis_client, learner)
    rows = client.get("/mastery").json()
    assert [r["status"] for r in rows] == ["weak", "strong"]
    assert rows[0]["name"] == "Concept 1"
    clock.now = T0 + timedelta(days=30)
    later = client.get("/mastery").json()
    assert {r["name"]: r["mastery"] for r in later}["Concept 0"] < 0.3
    summary = client.get("/summary").json()
    assert summary["concepts_total"] == 2
    assert summary["due"] == 2


def test_internal_endpoints_require_the_token(client: TestClient) -> None:
    assert client.post("/internal/ticks/reminders", json={"key": "k"}).status_code == 401
    bad = {"x-retenera-internal-token": "nope"}
    assert (
        client.post("/internal/ticks/reminders", json={"key": "k"}, headers=bad).status_code == 401
    )
    assert client.get("/internal/reminders/pending").status_code == 401


def test_internal_endpoints_fail_closed_without_a_configured_token(
    clean: None,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    blobstore: FilesystemBlobStore,
) -> None:
    app = create_app(
        engine=engine,
        redis_client=redis_client,
        blobstore=blobstore,
        settings=Settings(internal_api_token=""),
    )
    with TestClient(app) as bare:
        response = _tick(bare, "reminders", "k")
    assert response.status_code == 503


def test_double_fired_tick_executes_once(client: TestClient, engine: Engine, clock: Clock) -> None:
    question = _seed(engine, 1, 1)[0]
    _answer(client, question, 1)
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into question_schedule (question_id, user_id, due_at) "
                "values (:q, :u, :d) on conflict (question_id) do update set due_at = :d"
            ),
            {"q": question, "u": USER, "d": T0 - timedelta(hours=1)},
        )
    first = _tick(client, "reminders", "2026-03-01T09:00")
    second = _tick(client, "reminders", "2026-03-01T09:00")
    assert first.json()["status"] == "executed"
    assert first.json()["result"]["reminders_created"] == 1
    assert second.json()["status"] == "duplicate"
    assert second.json()["result"] == first.json()["result"]
    assert _scalar(engine, "select count(*) from reminders") == 1
    assert _scalar(engine, "select count(*) from outbox where event_type = 'reminder.due'") == 1


def test_missed_ticks_are_caught_up_by_the_next_run(
    client: TestClient, engine: Engine, clock: Clock
) -> None:
    question = _seed(engine, 1, 1)[0]
    _answer(client, question, 1)
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into question_schedule (question_id, user_id, due_at) values (:q, :u, :d)"
            ),
            {"q": question, "u": USER, "d": T0},
        )
    clock.now = T0 + timedelta(days=3)
    result = _tick(client, "reminders", "after-outage")
    assert result.json()["result"]["reminders_created"] == 1


def test_reminders_are_bucketed_and_delivery_is_tracked(
    client: TestClient, engine: Engine, clock: Clock
) -> None:
    question = _seed(engine, 1, 1)[0]
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into question_schedule (question_id, user_id, due_at) values (:q, :u, :d)"
            ),
            {"q": question, "u": USER, "d": T0 - timedelta(hours=2)},
        )
    _tick(client, "reminders", "a")
    clock.now = T0 + timedelta(minutes=20)
    again = _tick(client, "reminders", "b")
    assert again.json()["result"]["reminders_created"] == 0
    pending = client.get("/internal/reminders/pending", headers=_internal()).json()
    assert len(pending) == 1
    assert "1 review due" in pending[0]["text"]
    reminder_id = pending[0]["id"]
    done = client.post(f"/internal/reminders/{reminder_id}/delivered", headers=_internal())
    assert done.json() == {"delivered": True}
    assert client.post(
        f"/internal/reminders/{reminder_id}/delivered", headers=_internal()
    ).json() == {"delivered": False}
    assert client.get("/internal/reminders/pending", headers=_internal()).json() == []
    clock.now = T0 + timedelta(hours=7)
    next_bucket = _tick(client, "reminders", "c")
    assert next_bucket.json()["result"]["reminders_created"] == 1


def test_nightly_tick_snapshots_mastery_and_returns_a_digest(
    client: TestClient,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    learner: StreamConsumer,
) -> None:
    strong_q, weak_q = _seed(engine, 2, 1)
    _answer(client, strong_q, 5)
    _answer(client, weak_q, 1)
    _drain(engine, redis_client, learner)
    result = _tick(client, "nightly", "2026-03-01").json()
    assert result["status"] == "executed"
    assert result["result"]["snapshots_written"] == 2
    assert result["result"]["digest"]["weakest"] == ["Concept 1"]
    assert _scalar(engine, "select count(*) from mastery_snapshots") == 2
    repeat = _tick(client, "nightly", "2026-03-01")
    assert repeat.json()["status"] == "duplicate"
    assert _scalar(engine, "select count(*) from mastery_snapshots") == 2


def test_unknown_tick_is_404(client: TestClient) -> None:
    assert _tick(client, "nope", "k").status_code == 404


def test_review_page_is_served(client: TestClient) -> None:
    response = client.get("/review")
    assert response.status_code == 200
    assert "Show answer" in response.text


def test_session_due_and_null_session_attempt_queries_succeed(
    client: TestClient, engine: Engine
) -> None:
    q1, q2 = _seed(engine, 1, 2)
    with engine.begin() as conn:
        cid = conn.execute(
            text("select concept_id from questions where id = :q"), {"q": q1}
        ).scalar_one()
        sid = conn.execute(
            text(
                "insert into study_sessions (user_id, concept_id, scheduled_for, status) "
                "values (:u, :c, now(), 'scheduled') returning id"
            ),
            {"u": USER, "c": cid},
        ).scalar_one()
        conn.execute(
            text(
                "insert into study_session_items (session_id, question_id, seq) "
                "values (:s, :q1, 1), (:s, :q2, 2)"
            ),
            {"s": sid, "q1": q1, "q2": q2},
        )

    due = client.get("/due", params={"session_id": str(sid)}).json()
    assert [item["question_id"] for item in due] == [str(q1), str(q2)]
    assert all(item["is_new"] for item in due)

    # Submitting an attempt with session_id=None must not fail with Postgres datatype mismatch
    resp = _answer(client, q1, 4, session_id=None)
    assert resp.status_code == 202


def test_session_lifecycle_isolates_ordinary_reviews_and_supports_resume_and_completion(
    client: TestClient, engine: Engine
) -> None:
    q1, q2 = _seed(engine, 1, 2)
    with engine.begin() as conn:
        cid = conn.execute(
            text("select concept_id from questions where id = :q"), {"q": q1}
        ).scalar_one()
        sid = conn.execute(
            text(
                "insert into study_sessions "
                "(user_id, concept_id, due_questions, scheduled_for, status) "
                "values (:u, :c, 2, now(), 'scheduled') returning id"
            ),
            {"u": USER, "c": cid},
        ).scalar_one()
        conn.execute(
            text(
                "insert into study_session_items (session_id, question_id, seq) "
                "values (:s, :q1, 1), (:s, :q2, 2)"
            ),
            {"s": sid, "q1": q1, "q2": q2},
        )

    # 1. Ordinary review (session_id=None) must NOT advance or complete the scheduled session
    assert _answer(client, q1, 5).status_code == 202
    assert _answer(client, q2, 5).status_code == 202
    sess = client.get(f"/agent/sessions/{sid}").json()
    assert sess["status"] == "scheduled"
    assert sess["answered_items"] == 0
    assert sess["remaining_items"] == 2
    assert len(client.get("/due", params={"session_id": str(sid)}).json()) == 2

    # 2. Answering q1 inside the session transitions to in_progress and tracks partial progress
    assert _answer(client, q1, 4, session_id=str(sid)).status_code == 202
    sess = client.get(f"/agent/sessions/{sid}").json()
    assert sess["status"] == "in_progress"
    assert sess["answered_items"] == 1
    assert sess["remaining_items"] == 1
    assert [
        q["question_id"] for q in client.get("/due", params={"session_id": str(sid)}).json()
    ] == [str(q2)]

    # 3. Abandoning blocks /due until resumed, and resuming preserves partial progress
    assert client.post(f"/agent/sessions/{sid}/abandon").json()["status"] == "abandoned"
    assert client.get("/due", params={"session_id": str(sid)}).status_code == 409
    assert client.post(f"/agent/sessions/{sid}/resume").json()["status"] == "in_progress"

    # 4. Answering the final item completes the session and blocks further attempts on it
    assert _answer(client, q2, 5, session_id=str(sid)).status_code == 202
    sess = client.get(f"/agent/sessions/{sid}").json()
    assert sess["status"] == "completed"
    assert sess["answered_items"] == 2
    assert sess["remaining_items"] == 0
    assert _answer(client, q1, 5, session_id=str(sid)).status_code == 409


def test_attempt_rejects_question_not_assigned_to_session(
    client: TestClient, engine: Engine
) -> None:
    q1, q2 = _seed(engine, 1, 2)
    with engine.begin() as conn:
        cid = conn.execute(
            text("select concept_id from questions where id = :q"), {"q": q1}
        ).scalar_one()
        sid = conn.execute(
            text(
                "insert into study_sessions "
                "(user_id, concept_id, due_questions, scheduled_for, status) "
                "values (:u, :c, 1, now(), 'scheduled') returning id"
            ),
            {"u": USER, "c": cid},
        ).scalar_one()
        conn.execute(
            text(
                "insert into study_session_items (session_id, question_id, seq) values (:s, :q1, 1)"
            ),
            {"s": sid, "q1": q1},
        )

    assert _answer(client, q2, 4, session_id=str(sid)).status_code == 409
