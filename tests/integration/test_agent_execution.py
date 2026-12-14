"""Integration tests for Phase 6B agent job claiming, execution, and lease recovery."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from retenera_agent.executors import _commit_review_concept
from retenera_agent.worker import AgentWorker, ClaimedJob, LeaseLostError
from retenera_api.agent import generate_candidates
from retenera_api.main import create_app
from retenera_core.blobstore import FilesystemBlobStore
from retenera_core.config import Settings

DEFAULT_USER = UUID("00000000-0000-0000-0000-000000000001")


def test_concept_with_only_ungrounded_questions_remains_eligible_for_quiz(
    clean: None, engine: Engine
) -> None:
    with engine.begin() as conn:
        concept_id = conn.execute(
            text(
                "insert into concepts (user_id, name, summary) "
                "values (:u, 'Reliable UDP', 'A concept with no verified questions') returning id"
            ),
            {"u": DEFAULT_USER},
        ).scalar_one()
        conn.execute(
            text(
                "insert into questions (user_id, concept_id, prompt, answer) "
                "values (:u, :c, 'Unsupported prompt', 'Unsupported answer')"
            ),
            {"u": DEFAULT_USER, "c": concept_id},
        )
        conn.execute(
            text(
                "insert into learner_state "
                "(user_id, concept_id, mastery, attempt_count, correct_count, "
                "last_attempt_at, updated_at) "
                "values (:u, :c, 0.2, 2, 0, now(), now())"
            ),
            {"u": DEFAULT_USER, "c": concept_id},
        )

    with engine.connect() as conn:
        candidates = generate_candidates(
            conn, DEFAULT_USER, datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
        )

    quiz_candidates = [
        item
        for item in candidates
        if item.action_type == "generate_quiz" and item.payload.get("concept_id") == str(concept_id)
    ]
    assert len(quiz_candidates) == 1
    assert all(
        item.action_type != "review_concept"
        or item.payload.get("concept_id") != str(concept_id)
        for item in candidates
    )


def test_review_concept_does_not_accelerate_ungrounded_questions(
    clean: None, engine: Engine
) -> None:
    future = datetime(2099, 1, 1, tzinfo=UTC)
    with engine.begin() as conn:
        concept_id = conn.execute(
            text(
                "insert into concepts (user_id, name, summary) "
                "values (:u, 'Review guard', 'Only verified cards should be accelerated') "
                "returning id"
            ),
            {"u": DEFAULT_USER},
        ).scalar_one()
        grounded_id = conn.execute(
            text(
                "insert into questions (user_id, concept_id, prompt, answer, grounded) "
                "values (:u, :c, 'Verified prompt', 'Verified answer', true) returning id"
            ),
            {"u": DEFAULT_USER, "c": concept_id},
        ).scalar_one()
        ungrounded_id = conn.execute(
            text(
                "insert into questions (user_id, concept_id, prompt, answer, grounded) "
                "values (:u, :c, 'Hidden prompt', 'Hidden answer', false) returning id"
            ),
            {"u": DEFAULT_USER, "c": concept_id},
        ).scalar_one()
        conn.execute(
            text(
                "insert into question_schedule (user_id, question_id, due_at) "
                "values (:u, :grounded, :future), (:u, :ungrounded, :future)"
            ),
            {
                "u": DEFAULT_USER,
                "grounded": grounded_id,
                "ungrounded": ungrounded_id,
                "future": future,
            },
        )
        _commit_review_concept(
            conn, user_id=DEFAULT_USER, payload={"concept_id": str(concept_id)}
        )

    with engine.connect() as conn:
        due_by_grounding = {
            bool(row.grounded): row.due_at
            for row in conn.execute(
                text(
                    "select q.grounded, s.due_at from question_schedule s "
                    "join questions q on q.id = s.question_id "
                    "where q.concept_id = :c and s.user_id = :u"
                ),
                {"c": concept_id, "u": DEFAULT_USER},
            )
        }

    assert due_by_grounding[True] < future
    assert due_by_grounding[False] == future


def test_agent_run_enqueues_and_worker_executes_tier0_job(
    clean: None,
    engine: Engine,
    redis_client: object,
    blobstore: FilesystemBlobStore,
) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into concepts (user_id, name, summary) "
                "values (:u, 'Transactional Outbox', 'ACID event table pattern')"
            ),
            {"u": DEFAULT_USER},
        )

    app = create_app(
        engine=engine,
        redis_client=redis_client,  # type: ignore[arg-type]
        blobstore=blobstore,
        settings=Settings(default_user_id=DEFAULT_USER),
    )
    app.state.clock = lambda: datetime(2026, 12, 4, 12, 0, tzinfo=UTC)

    with TestClient(app) as client:
        resp = client.post(
            "/agent/runs",
            json={"mode": "proactive", "available_minutes": 30, "idempotency_key": "it-run-001"},
        )
        assert resp.status_code == 202
        run_id = resp.json()["run_id"]

        worker = AgentWorker(engine, worker_id="it-worker")
        assert worker.process_one() is True

        detail = client.get(f"/agent/runs/{run_id}").json()
        assert detail["run"]["status"] == "completed"
        assert detail["actions"][0]["status"] == "executed"
        assert detail["jobs"][0]["status"] == "completed"


def test_agent_run_observation_counts_only_grounded_due_questions(
    clean: None,
    engine: Engine,
    redis_client: object,
    blobstore: FilesystemBlobStore,
) -> None:
    with engine.begin() as conn:
        concept_id = conn.execute(
            text(
                "insert into concepts (user_id, name, summary) "
                "values (:u, 'Verified coverage', 'Grounding controls review eligibility') "
                "returning id"
            ),
            {"u": DEFAULT_USER},
        ).scalar_one()
        question_id = conn.execute(
            text(
                "insert into questions (user_id, concept_id, prompt, answer) "
                "values (:u, :c, 'Unverified prompt', 'Unverified answer') returning id"
            ),
            {"u": DEFAULT_USER, "c": concept_id},
        ).scalar_one()
        conn.execute(
            text(
                "insert into question_schedule (user_id, question_id, due_at) "
                "values (:u, :q, :due)"
            ),
            {
                "u": DEFAULT_USER,
                "q": question_id,
                "due": datetime(2026, 12, 15, 11, 0, tzinfo=UTC),
            },
        )

    app = create_app(
        engine=engine,
        redis_client=redis_client,  # type: ignore[arg-type]
        blobstore=blobstore,
        settings=Settings(default_user_id=DEFAULT_USER),
    )
    app.state.clock = lambda: datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    with TestClient(app) as client:
        response = client.post(
            "/agent/runs",
            json={
                "mode": "proactive",
                "available_minutes": 30,
                "idempotency_key": "grounded-observation-001",
            },
        )
        assert response.status_code == 202
        detail = client.get(f"/agent/runs/{response.json()['run_id']}")
        assert detail.status_code == 200
        assert detail.json()["run"]["observation"]["due"] == 0


def test_expired_lease_is_recovered_by_another_worker(clean: None, engine: Engine) -> None:
    with engine.begin() as conn:
        cid = conn.execute(
            text(
                "insert into concepts (user_id, name, summary) "
                "values (:u, 'HNSW Index', 'Approximate nearest neighbor graph') returning id"
            ),
            {"u": DEFAULT_USER},
        ).scalar_one()
        run_id = conn.execute(
            text(
                "insert into agent_runs (user_id, mode, status, idempotency_key) "
                "values (:u, 'proactive', 'planned', 'lease-recovery-001') returning id"
            ),
            {"u": DEFAULT_USER},
        ).scalar_one()
        action_id = conn.execute(
            text(
                "insert into proposed_actions "
                "(run_id, user_id, candidate_key, action_type, payload, "
                "tier, status, idempotency_key) "
                "values (:r, :u, 'quiz:hnsw', 'generate_quiz', "
                "cast(:p as jsonb), 0, 'approved', 'act-lease-001') returning id"
            ),
            {"r": run_id, "u": DEFAULT_USER, "p": f'{{"concept_id": "{cid}"}}'},
        ).scalar_one()
        conn.execute(
            text(
                "insert into agent_jobs "
                "(action_id, run_id, user_id, action_type, payload, status, attempts, "
                "lease_owner, lease_expires_at) "
                "values (:a, :r, :u, 'generate_quiz', cast(:p as jsonb), 'running', 1, "
                "'dead-worker', now() - interval '5 minutes')"
            ),
            {"a": action_id, "r": run_id, "u": DEFAULT_USER, "p": f'{{"concept_id": "{cid}"}}'},
        )

    worker = AgentWorker(engine, worker_id="survivor-worker")
    assert worker.process_one() is True

    with engine.connect() as conn:
        row = conn.execute(
            text("select status, attempts from agent_jobs where action_id = :a"),
            {"a": action_id},
        ).one()
        assert row.status == "completed"
        assert row.attempts == 2


def test_final_attempt_expired_lease_is_marked_failed_not_stuck(
    clean: None, engine: Engine
) -> None:
    with engine.begin() as conn:
        cid = conn.execute(
            text(
                "insert into concepts (user_id, name, summary) "
                "values (:u, 'Outbox', 'Transactional outbox') returning id"
            ),
            {"u": DEFAULT_USER},
        ).scalar_one()
        run_id = conn.execute(
            text(
                "insert into agent_runs (user_id, mode, status, idempotency_key) "
                "values (:u, 'proactive', 'running', 'final-attempt-001') returning id"
            ),
            {"u": DEFAULT_USER},
        ).scalar_one()
        action_id = conn.execute(
            text(
                "insert into proposed_actions "
                "(run_id, user_id, candidate_key, action_type, payload, "
                "tier, status, idempotency_key) "
                "values (:r, :u, 'quiz:outbox', 'generate_quiz', "
                "cast(:p as jsonb), 0, 'approved', 'act-final-001') returning id"
            ),
            {"r": run_id, "u": DEFAULT_USER, "p": f'{{"concept_id": "{cid}"}}'},
        ).scalar_one()
        conn.execute(
            text(
                "insert into agent_jobs "
                "(action_id, run_id, user_id, action_type, payload, "
                "status, attempts, max_attempts, lease_owner, lease_expires_at) "
                "values (:a, :r, :u, 'generate_quiz', cast(:p as jsonb), 'running', 3, 3, "
                "'dead-worker', now() - interval '5 minutes')"
            ),
            {"a": action_id, "r": run_id, "u": DEFAULT_USER, "p": f'{{"concept_id": "{cid}"}}'},
        )

    worker = AgentWorker(engine, worker_id="sweeper-worker")
    assert worker.process_one() is False

    with engine.connect() as conn:
        job_row = conn.execute(
            text("select status, last_error from agent_jobs where action_id = :a"),
            {"a": action_id},
        ).one()
        run_status = conn.execute(
            text("select status from agent_runs where id = :r"),
            {"r": run_id},
        ).scalar_one()
        assert job_row.status == "failed"
        assert "final permitted attempt" in str(job_row.last_error)
        assert run_status == "failed"


def test_tier1_approval_endpoints_require_internal_token(
    clean: None,
    engine: Engine,
    redis_client: object,
    blobstore: FilesystemBlobStore,
) -> None:
    with engine.begin() as conn:
        run_id = conn.execute(
            text(
                "insert into agent_runs (user_id, mode, status, idempotency_key) "
                "values (:u, 'proactive', 'awaiting_approval', 'auth-approval-run') returning id"
            ),
            {"u": DEFAULT_USER},
        ).scalar_one()
        action_id = conn.execute(
            text(
                "insert into proposed_actions "
                "(run_id, user_id, candidate_key, action_type, payload, tier, status, "
                "idempotency_key) "
                "values (:r, :u, 'session:auth', 'schedule_session', '{}'::jsonb, "
                "1, 'proposed', 'auth-approval-action') returning id"
            ),
            {"r": run_id, "u": DEFAULT_USER},
        ).scalar_one()

    app = create_app(
        engine=engine,
        redis_client=redis_client,  # type: ignore[arg-type]
        blobstore=blobstore,
        settings=Settings(default_user_id=DEFAULT_USER, internal_api_token="test-internal-token"),
    )
    headers = {"x-retenera-internal-token": "test-internal-token"}
    with TestClient(app) as client:
        assert client.get("/agent/approvals").status_code == 401
        assert (
            client.get(
                "/agent/approvals", headers={"x-retenera-internal-token": "wrong"}
            ).status_code
            == 401
        )
        pending = client.get("/agent/approvals", headers=headers)
        assert pending.status_code == 200
        assert any(item["id"] == str(action_id) for item in pending.json())

        denied = client.post(f"/agent/actions/{action_id}/decision", json={"decision": "approve"})
        assert denied.status_code == 401
        approved = client.post(
            f"/agent/actions/{action_id}/decision",
            json={"decision": "approve"},
            headers=headers,
        )
        assert approved.status_code == 200
        assert approved.json()["status"] == "approved"


def test_tier1_approval_endpoints_fail_closed_without_configured_token(
    clean: None,
    engine: Engine,
    redis_client: object,
    blobstore: FilesystemBlobStore,
) -> None:
    app = create_app(
        engine=engine,
        redis_client=redis_client,  # type: ignore[arg-type]
        blobstore=blobstore,
        settings=Settings(default_user_id=DEFAULT_USER, internal_api_token=""),
    )
    with TestClient(app) as client:
        assert client.get("/agent/approvals").status_code == 503


def test_expired_lease_cannot_commit_even_before_reclaim(clean: None, engine: Engine) -> None:
    """An expired owner is fenced even if no replacement worker has claimed the job."""
    from uuid import uuid4

    with engine.begin() as conn:
        concept_id = conn.execute(
            text(
                "insert into concepts (user_id, name, summary) "
                "values (:u, 'Lease fencing', 'Expired leases cannot commit') returning id"
            ),
            {"u": DEFAULT_USER},
        ).scalar_one()
        run_id = conn.execute(
            text(
                "insert into agent_runs (user_id, mode, status, idempotency_key) "
                "values (:u, 'proactive', 'running', :key) returning id"
            ),
            {"u": DEFAULT_USER, "key": f"expired-owner-{uuid4()}"},
        ).scalar_one()
        action_id = conn.execute(
            text(
                "insert into proposed_actions "
                "(run_id, user_id, candidate_key, action_type, payload, tier, status, "
                "idempotency_key) "
                "values (:r, :u, 'review:lease', 'review_concept', "
                "cast(:p as jsonb), 0, 'approved', :key) returning id"
            ),
            {
                "r": run_id,
                "u": DEFAULT_USER,
                "p": f'{{"concept_id": "{concept_id}"}}',
                "key": f"expired-action-{uuid4()}",
            },
        ).scalar_one()
        job_id = conn.execute(
            text(
                "insert into agent_jobs "
                "(action_id, run_id, user_id, action_type, payload, status, attempts, "
                "lease_owner, lease_token, lease_expires_at) "
                "values (:a, :r, :u, 'review_concept', cast(:p as jsonb), "
                "'running', 1, 'stale-worker', :token, now() - interval '1 second') "
                "returning id"
            ),
            {
                "a": action_id,
                "r": run_id,
                "u": DEFAULT_USER,
                "p": f'{{"concept_id": "{concept_id}"}}',
                "token": uuid4(),
            },
        ).scalar_one()
        lease_token = conn.execute(
            text("select lease_token from agent_jobs where id = :id"), {"id": job_id}
        ).scalar_one()

    job = ClaimedJob(
        id=job_id,
        action_id=action_id,
        run_id=run_id,
        user_id=DEFAULT_USER,
        action_type="review_concept",
        payload={"concept_id": str(concept_id)},
        attempts=1,
        max_attempts=3,
        lease_token=lease_token,
    )
    worker = AgentWorker(engine, worker_id="stale-worker")
    with engine.begin() as conn, pytest.raises(LeaseLostError):
        worker._mark_completed(conn, job, {"action": "review_concept"})
    with engine.connect() as conn:
        assert (
            conn.execute(
                text("select status from agent_jobs where id = :id"), {"id": job_id}
            ).scalar_one()
            == "running"
        )
        assert (
            conn.execute(
                text("select status from proposed_actions where id = :id"), {"id": action_id}
            ).scalar_one()
            == "approved"
        )


def test_expired_lease_cannot_mark_job_failed_before_reclaim(clean: None, engine: Engine) -> None:
    """An expired owner cannot schedule retries or mark failure after its lease ends."""
    from uuid import uuid4

    with engine.begin() as conn:
        concept_id = conn.execute(
            text(
                "insert into concepts (user_id, name, summary) "
                "values (:u, 'Failure lease fencing', 'Expired leases cannot fail jobs') "
                "returning id"
            ),
            {"u": DEFAULT_USER},
        ).scalar_one()
        run_id = conn.execute(
            text(
                "insert into agent_runs (user_id, mode, status, idempotency_key) "
                "values (:u, 'proactive', 'running', :key) returning id"
            ),
            {"u": DEFAULT_USER, "key": f"expired-failure-owner-{uuid4()}"},
        ).scalar_one()
        action_id = conn.execute(
            text(
                "insert into proposed_actions "
                "(run_id, user_id, candidate_key, action_type, payload, tier, status, "
                "idempotency_key) "
                "values (:r, :u, 'review:failure-lease', 'review_concept', "
                "cast(:p as jsonb), 0, 'approved', :key) returning id"
            ),
            {
                "r": run_id,
                "u": DEFAULT_USER,
                "p": f'{{"concept_id": "{concept_id}"}}',
                "key": f"expired-failure-action-{uuid4()}",
            },
        ).scalar_one()
        job_id = conn.execute(
            text(
                "insert into agent_jobs "
                "(action_id, run_id, user_id, action_type, payload, status, attempts, "
                "lease_owner, lease_token, lease_expires_at, last_error) "
                "values (:a, :r, :u, 'review_concept', cast(:p as jsonb), "
                "'running', 1, 'stale-worker', :token, now() - interval '1 second', null) "
                "returning id"
            ),
            {
                "a": action_id,
                "r": run_id,
                "u": DEFAULT_USER,
                "p": f'{{"concept_id": "{concept_id}"}}',
                "token": uuid4(),
            },
        ).scalar_one()
        lease_token = conn.execute(
            text("select lease_token from agent_jobs where id = :id"), {"id": job_id}
        ).scalar_one()

    job = ClaimedJob(
        id=job_id,
        action_id=action_id,
        run_id=run_id,
        user_id=DEFAULT_USER,
        action_type="review_concept",
        payload={"concept_id": str(concept_id)},
        attempts=1,
        max_attempts=3,
        lease_token=lease_token,
    )
    worker = AgentWorker(engine, worker_id="stale-worker")
    assert worker.renew_lease(job.id, job.lease_token) is False
    with engine.begin() as conn:
        worker._mark_failed(conn, job, "late worker error")

    with engine.connect() as conn:
        row = conn.execute(
            text(
                "select status, attempts, last_error, lease_token, lease_expires_at "
                "from agent_jobs where id = :id"
            ),
            {"id": job_id},
        ).one()
        assert row.status == "running"
        assert row.attempts == 1
        assert row.last_error is None
        assert row.lease_token == lease_token
        assert row.lease_expires_at < conn.execute(text("select now()")).scalar_one()
        assert (
            conn.execute(
                text("select status from proposed_actions where id = :id"), {"id": action_id}
            ).scalar_one()
            == "approved"
        )
