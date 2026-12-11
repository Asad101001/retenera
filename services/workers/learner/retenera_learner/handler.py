from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from retenera_core.events import AttemptSubmitted, Event, MasteryUpdated, make_event
from retenera_core.learning.store import rebuild_concept, rebuild_question
from retenera_core.logging import get_logger
from retenera_core.metrics import INTERVENTION_ATTRIBUTIONS, LEARNER_UPDATES
from retenera_core.outbox import enqueue

log = get_logger("retenera.learner")

# An outcome only counts toward strategy weights if the attributed attempt
# happens within this window; later attempts reflect too many other influences.
ATTRIBUTION_WINDOW_DAYS = 14
IMPROVEMENT_EPSILON = 0.01


def _credit_strategy(
    conn: Connection,
    *,
    user_id: UUID,
    strategy: str,
    mastery_before: float,
    mastery_after: float,
    in_window: bool,
) -> None:
    if not in_window:
        INTERVENTION_ATTRIBUTIONS.labels(strategy, "expired").inc()
        return
    improved = 1 if (mastery_after - mastery_before) > IMPROVEMENT_EPSILON else 0
    conn.execute(
        text(
            "insert into strategy_stats (user_id, strategy, trials, successes, "
            "measured, improved) values (:u, :s, 0, 0, 1, :i) "
            "on conflict (user_id, strategy) do update set "
            "measured = strategy_stats.measured + 1, "
            "improved = strategy_stats.improved + :i, updated_at = now()"
        ),
        {"u": user_id, "s": strategy, "i": improved},
    )
    INTERVENTION_ATTRIBUTIONS.labels(strategy, "improved" if improved else "not_improved").inc()


class LearnerHandler:
    def _attribute_outcomes(
        self,
        conn: Connection,
        *,
        user_id: UUID,
        attempt_id: UUID,
        question_id: UUID,
        concept_id: UUID,
        session_id: UUID | None,
        attempt_time: datetime,
        mastery: float,
    ) -> None:
        session_completed = False
        if session_id is not None:
            sess_row = conn.execute(
                text(
                    "select status, completed_by_attempt_id from study_sessions "
                    "where id = :sid and user_id = :u"
                ),
                {"sid": session_id, "u": user_id},
            ).one_or_none()
            if sess_row is not None and sess_row.status == "completed":
                completing_attempt_id = sess_row.completed_by_attempt_id
                if completing_attempt_id is None:
                    # Pre-0014 sessions lack a recorded completing attempt. Infer it
                    # only when every assigned item has an answer.
                    completing_attempt_id = conn.execute(
                        text(
                            "select a.id from attempts a "
                            "join study_session_items si "
                            "on si.session_id = a.session_id and si.question_id = a.question_id "
                            "where a.session_id = :sid and a.user_id = :u "
                            "and (select count(*) from study_session_items "
                            "     where session_id = :sid) > 0 "
                            "and not exists ("
                            "  select 1 from study_session_items missing "
                            "  where missing.session_id = :sid "
                            "  and not exists ("
                            "    select 1 from attempts answered "
                            "    where answered.session_id = :sid and answered.user_id = :u "
                            "    and answered.question_id = missing.question_id"
                            "  )"
                            ") "
                            "order by a.answered_at desc, a.id desc limit 1"
                        ),
                        {"sid": session_id, "u": user_id},
                    ).scalar_one_or_none()
                session_completed = completing_attempt_id == attempt_id

        # 1. Session-bound interventions (schedule_session): measure only when that exact
        #    scheduled session completes; never credit from unrelated or partial attempts.
        if session_id is not None and session_completed:
            sess_outcomes = conn.execute(
                text(
                    "update intervention_outcomes io "
                    "set mastery_after = :m, "
                    "delta_mastery = round(cast(:m - io.mastery_before as numeric), 6), "
                    "measured_at = :at, "
                    "attributed_attempt_id = :aid, "
                    "attribution_type = case "
                    "  when (cast(:at as timestamptz) - io.created_at) "
                    "       <= make_interval(days => :window) "
                    "  then 'session_completed' else 'expired' end "
                    "where io.user_id = :u and io.session_id = :sid "
                    "and io.measured_at is null and io.created_at <= :at "
                    "returning io.strategy, io.mastery_before, "
                    "(cast(:at as timestamptz) - io.created_at) "
                    "<= make_interval(days => :window) as in_window"
                ),
                {
                    "m": mastery,
                    "at": attempt_time,
                    "aid": attempt_id,
                    "u": user_id,
                    "sid": session_id,
                    "window": ATTRIBUTION_WINDOW_DAYS,
                },
            ).all()
            for out in sess_outcomes:
                _credit_strategy(
                    conn,
                    user_id=user_id,
                    strategy=str(out.strategy),
                    mastery_before=float(out.mastery_before),
                    mastery_after=mastery,
                    in_window=bool(out.in_window),
                )

        # 2. Question-bound interventions (generate_quiz): measure only when the learner
        #    actually attempts that specific generated question.
        q_outcomes = conn.execute(
            text(
                "update intervention_outcomes io "
                "set mastery_after = :m, "
                "delta_mastery = round(cast(:m - io.mastery_before as numeric), 6), "
                "measured_at = :at, "
                "attributed_attempt_id = :aid, "
                "attribution_type = case "
                "  when (cast(:at as timestamptz) - io.created_at) "
                "       <= make_interval(days => :window) "
                "  then 'generated_question' else 'expired' end "
                "where io.user_id = :u and io.question_id = :qid "
                "and io.measured_at is null and io.created_at <= :at "
                "returning io.strategy, io.mastery_before, "
                "(cast(:at as timestamptz) - io.created_at) "
                "<= make_interval(days => :window) as in_window"
            ),
            {
                "m": mastery,
                "at": attempt_time,
                "aid": attempt_id,
                "u": user_id,
                "qid": question_id,
                "window": ATTRIBUTION_WINDOW_DAYS,
            },
        ).all()
        for out in q_outcomes:
            _credit_strategy(
                conn,
                user_id=user_id,
                strategy=str(out.strategy),
                mastery_before=float(out.mastery_before),
                mastery_after=mastery,
                in_window=bool(out.in_window),
            )

        # 3. Concept-level interventions (review_concept or untargeted interventions where
        #    session_id is null and question_id is null): credit only the latest open row
        #    and mark older overlapping concept-level rows as superseded.
        concept_outcomes = conn.execute(
            text(
                "with latest as ("
                "  select id from intervention_outcomes "
                "  where user_id = :u and concept_id = :c "
                "  and session_id is null and question_id is null "
                "  and measured_at is null and created_at <= :at "
                "  order by created_at desc, id desc limit 1"
                ") "
                "update intervention_outcomes io "
                "set mastery_after = :m, "
                "delta_mastery = round(cast(:m - io.mastery_before as numeric), 6), "
                "measured_at = :at, "
                "attributed_attempt_id = :aid, "
                "attribution_type = case "
                "  when (cast(:at as timestamptz) - io.created_at) "
                "       <= make_interval(days => :window) "
                "  then 'concept_review' else 'expired' end "
                "from latest where io.id = latest.id "
                "returning io.strategy, io.mastery_before, "
                "(cast(:at as timestamptz) - io.created_at) "
                "<= make_interval(days => :window) as in_window"
            ),
            {
                "m": mastery,
                "at": attempt_time,
                "aid": attempt_id,
                "u": user_id,
                "c": concept_id,
                "window": ATTRIBUTION_WINDOW_DAYS,
            },
        ).all()
        if concept_outcomes:
            conn.execute(
                text(
                    "update intervention_outcomes "
                    "set mastery_after = mastery_before, "
                    "delta_mastery = 0.0, "
                    "measured_at = :at, "
                    "attribution_type = 'superseded' "
                    "where user_id = :u and concept_id = :c "
                    "and session_id is null and question_id is null "
                    "and measured_at is null and created_at <= :at"
                ),
                {"at": attempt_time, "u": user_id, "c": concept_id},
            )
        for out in concept_outcomes:
            _credit_strategy(
                conn,
                user_id=user_id,
                strategy=str(out.strategy),
                mastery_before=float(out.mastery_before),
                mastery_after=mastery,
                in_window=bool(out.in_window),
            )

    def on_attempt_submitted(self, conn: Connection, event: Event) -> None:
        payload = AttemptSubmitted.model_validate(event.payload)
        schedule = rebuild_question(conn, event.user_id, payload.question_id)
        mastery = rebuild_concept(conn, event.user_id, payload.concept_id)

        attempt_time = payload.answered_at
        session_id = payload.session_id
        if attempt_time is None or session_id is None:
            attempt_row: Any = conn.execute(
                text(
                    "select session_id, answered_at from attempts where id = :aid and user_id = :u"
                ),
                {"aid": payload.attempt_id, "u": event.user_id},
            ).one_or_none()
            if attempt_row is not None:
                if session_id is None:
                    session_id = attempt_row.session_id
                if attempt_time is None and attempt_row.answered_at is not None:
                    attempt_time = attempt_row.answered_at
        if attempt_time is None:
            attempt_time = event.occurred_at

        self._attribute_outcomes(
            conn,
            user_id=event.user_id,
            attempt_id=payload.attempt_id,
            question_id=payload.question_id,
            concept_id=payload.concept_id,
            session_id=session_id,
            attempt_time=attempt_time,
            mastery=mastery,
        )

        LEARNER_UPDATES.labels("attempt").inc()
        enqueue(
            conn,
            make_event(
                MasteryUpdated(
                    concept_id=payload.concept_id,
                    question_id=payload.question_id,
                    mastery=mastery,
                    next_due_at=schedule.due_at if schedule else None,
                ),
                user_id=event.user_id,
            ),
        )
        log.info(
            "learner_state_updated",
            question_id=str(payload.question_id),
            concept_id=str(payload.concept_id),
            mastery=round(mastery, 3),
        )


def within_attribution_window(created_at: datetime, measured_at: datetime) -> bool:
    return (measured_at - created_at) <= timedelta(days=ATTRIBUTION_WINDOW_DAYS)
