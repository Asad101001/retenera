"""Integration tests for the autonomous loop: nightly planning and outcome feedback."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import Engine, text

from retenera_agent.worker import AgentWorker
from retenera_api.agent import _action_success_weights
from retenera_api.ticks import run_nightly
from retenera_core.config import Settings
from retenera_core.events import AttemptSubmitted, make_event
from retenera_learner.handler import LearnerHandler

USER = UUID("00000000-0000-0000-0000-000000000001")
CFG = Settings(default_user_id=USER)
DAY1 = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)


def _count(engine: Engine, sql: str, **params: object) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text(sql), params).scalar_one())


def _concept(engine: Engine, name: str = "Transactional Outbox") -> UUID:
    with engine.begin() as conn:
        return conn.execute(
            text("insert into concepts (user_id, name, summary) values (:u, :n, 's') returning id"),
            {"u": USER, "n": name},
        ).scalar_one()


def test_nightly_tick_plans_one_run_and_is_idempotent(clean: None, engine: Engine) -> None:
    _concept(engine)
    with engine.begin() as conn:
        first = run_nightly(conn, CFG, DAY1)
    with engine.begin() as conn:
        second = run_nightly(conn, CFG, DAY1 + timedelta(hours=3))
    assert first["agent_runs_created"] == 1
    assert second["agent_runs_created"] == 0
    assert _count(engine, "select count(*) from agent_runs") == 1
    assert _count(engine, "select count(*) from agent_jobs") == 1


def test_nightly_tick_skips_users_with_nothing_to_do(clean: None, engine: Engine) -> None:
    with engine.begin() as conn:
        result = run_nightly(conn, CFG, DAY1)
    assert result["agent_runs_created"] == 0
    assert _count(engine, "select count(*) from agent_runs") == 0


def test_next_night_does_not_repropose_open_actions(clean: None, engine: Engine) -> None:
    _concept(engine)
    with engine.begin() as conn:
        run_nightly(conn, CFG, DAY1)
    with engine.begin() as conn:
        next_night = run_nightly(conn, CFG, DAY1 + timedelta(days=1))
    assert next_night["agent_runs_created"] == 0
    assert _count(engine, "select count(*) from proposed_actions") == 1


def test_nightly_agent_job_executes_and_records_an_outcome_row(clean: None, engine: Engine) -> None:
    cid = _concept(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into questions (user_id, concept_id, prompt, answer, grounded) "
                "values (:u, :c, 'Q', 'A', true)"
            ),
            {"u": USER, "c": cid},
        )
        conn.execute(
            text(
                "insert into learner_state (user_id, concept_id, mastery, attempt_count) "
                "values (:u, :c, 0.2, 3)"
            ),
            {"u": USER, "c": cid},
        )
    with engine.begin() as conn:
        result = run_nightly(conn, CFG, DAY1)
    assert result["agent_runs_created"] == 1
    assert AgentWorker(engine, worker_id="loop-worker").process_one() is True
    assert _count(engine, "select count(*) from intervention_outcomes") == 1
    assert (
        _count(engine, "select count(*) from intervention_outcomes where measured_at is null") == 1
    )


def _attempt(engine: Engine, concept_id: UUID, grade: int) -> None:
    with engine.begin() as conn:
        qid = conn.execute(
            text(
                "insert into questions (user_id, concept_id, prompt, answer, grounded) "
                "values (:u, :c, :p, 'A', true) returning id"
            ),
            {"u": USER, "c": concept_id, "p": f"Q{uuid4()}"},
        ).scalar_one()
        attempt_id = uuid4()
        conn.execute(
            text(
                "insert into attempts (id, user_id, question_id, grade, answered_at) "
                "values (:id, :u, :q, :g, now())"
            ),
            {"id": attempt_id, "u": USER, "q": qid, "g": grade},
        )
        event = make_event(
            AttemptSubmitted(
                attempt_id=attempt_id, question_id=qid, concept_id=concept_id, grade=grade
            ),
            user_id=USER,
        )
        LearnerHandler().on_attempt_submitted(conn, event)


def _outcome(engine: Engine, concept_id: UUID, *, age_days: int, before: float) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into intervention_outcomes "
                "(user_id, strategy, concept_id, mastery_before, created_at) "
                "values (:u, 'review_concept', :c, :b, now() - make_interval(days => :d))"
            ),
            {"u": USER, "c": concept_id, "b": before, "d": age_days},
        )


def _stats(engine: Engine) -> tuple[int, int, int, int]:
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "select trials, successes, measured, improved from strategy_stats "
                "where user_id = :u and strategy = 'review_concept'"
            ),
            {"u": USER},
        ).one_or_none()
    return (0, 0, 0, 0) if row is None else (row.trials, row.successes, row.measured, row.improved)


def test_unmeasured_outcome_does_not_change_strategy_stats(clean: None, engine: Engine) -> None:
    cid = _concept(engine)
    _outcome(engine, cid, age_days=0, before=0.2)
    assert _stats(engine) == (0, 0, 0, 0)
    with engine.connect() as conn:
        assert _action_success_weights(conn, USER) == {}


def test_improved_outcome_is_credited_once_after_the_first_attempt(
    clean: None, engine: Engine
) -> None:
    cid = _concept(engine)
    _outcome(engine, cid, age_days=1, before=0.0)
    _attempt(engine, cid, grade=5)
    assert _stats(engine) == (0, 0, 1, 1)
    _attempt(engine, cid, grade=5)
    assert _stats(engine) == (0, 0, 1, 1)


def test_non_improving_outcome_counts_as_measured_not_improved(clean: None, engine: Engine) -> None:
    cid = _concept(engine)
    _outcome(engine, cid, age_days=1, before=0.99)
    _attempt(engine, cid, grade=0)
    assert _stats(engine) == (0, 0, 1, 0)


def test_outcome_measured_outside_attribution_window_is_not_credited(
    clean: None, engine: Engine
) -> None:
    cid = _concept(engine)
    _outcome(engine, cid, age_days=30, before=0.0)
    _attempt(engine, cid, grade=5)
    assert _stats(engine) == (0, 0, 0, 0)
    assert (
        _count(engine, "select count(*) from intervention_outcomes where measured_at is not null")
        == 1
    )


def _set_stats(engine: Engine, trials: int, successes: int, measured: int, improved: int) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into strategy_stats (user_id, strategy, trials, successes, measured, "
                "improved) values (:u, 'review_concept', :t, :s, :m, :i)"
            ),
            {"u": USER, "t": trials, "s": successes, "m": measured, "i": improved},
        )


def test_weights_follow_measured_outcomes_and_ignore_unmeasured_executions(
    clean: None, engine: Engine
) -> None:
    _set_stats(engine, trials=20, successes=20, measured=0, improved=0)
    with engine.connect() as conn:
        assert _action_success_weights(conn, USER)["review_concept"] == 1.0

    with engine.begin() as conn:
        conn.execute(text("truncate strategy_stats"))
    _set_stats(engine, trials=20, successes=20, measured=10, improved=9)
    with engine.connect() as conn:
        good = _action_success_weights(conn, USER)["review_concept"]
    with engine.begin() as conn:
        conn.execute(text("truncate strategy_stats"))
    _set_stats(engine, trials=20, successes=20, measured=10, improved=1)
    with engine.connect() as conn:
        poor = _action_success_weights(conn, USER)["review_concept"]
    assert good > 1.0 > poor >= 0.25


def test_repeated_execution_failures_lower_the_weight_but_never_to_zero(
    clean: None, engine: Engine
) -> None:
    _set_stats(engine, trials=40, successes=0, measured=0, improved=0)
    with engine.connect() as conn:
        weight = _action_success_weights(conn, USER)["review_concept"]
    assert 0.25 <= weight < 0.5


def test_overlapping_interventions_with_null_action_id_credit_only_latest(
    clean: None, engine: Engine
) -> None:
    cid = _concept(engine)
    _outcome(engine, cid, age_days=2, before=0.0)
    _outcome(engine, cid, age_days=1, before=0.0)
    _attempt(engine, cid, grade=5)
    assert _stats(engine) == (0, 0, 1, 1)
    assert (
        _count(engine, "select count(*) from intervention_outcomes where measured_at is null") == 0
    )
