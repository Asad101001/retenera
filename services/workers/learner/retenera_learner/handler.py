from sqlalchemy import Connection, text

from retenera_core.events import AttemptSubmitted, Event, MasteryUpdated, make_event
from retenera_core.learning.store import rebuild_concept, rebuild_question
from retenera_core.logging import get_logger
from retenera_core.metrics import LEARNER_UPDATES
from retenera_core.outbox import enqueue

log = get_logger("retenera.learner")

# An outcome only counts toward strategy weights if the first attempt after the intervention
# happens within this window; later attempts reflect too many other influences. Outcomes with
# no attempt yet stay unmeasured and do not affect planning.
ATTRIBUTION_WINDOW_DAYS = 14
IMPROVEMENT_EPSILON = 0.01


class LearnerHandler:
    def on_attempt_submitted(self, conn: Connection, event: Event) -> None:
        payload = AttemptSubmitted.model_validate(event.payload)
        schedule = rebuild_question(conn, event.user_id, payload.question_id)
        mastery = rebuild_concept(conn, event.user_id, payload.concept_id)
        measured = conn.execute(
            text(
                "with latest as ("
                "  select action_id from intervention_outcomes "
                "  where user_id = :u and concept_id = :c and measured_at is null "
                "  order by created_at desc limit 1"
                ") "
                "update intervention_outcomes io set mastery_after = :m, measured_at = now() "
                "from latest where io.action_id = latest.action_id "
                "returning io.strategy, io.mastery_before, "
                "(now() - io.created_at) <= make_interval(days => :window) as in_window"
            ),
            {
                "m": mastery,
                "u": event.user_id,
                "c": payload.concept_id,
                "window": ATTRIBUTION_WINDOW_DAYS,
            },
        ).all()
        conn.execute(
            text(
                "update intervention_outcomes "
                "set mastery_after = mastery_before, measured_at = now() "
                "where user_id = :u and concept_id = :c and measured_at is null"
            ),
            {"u": event.user_id, "c": payload.concept_id},
        )
        for outcome in measured:
            if not outcome.in_window:
                continue
            improved = 1 if mastery - float(outcome.mastery_before) > IMPROVEMENT_EPSILON else 0
            conn.execute(
                text(
                    "insert into strategy_stats (user_id, strategy, trials, successes, "
                    "measured, improved) values (:u, :s, 0, 0, 1, :i) "
                    "on conflict (user_id, strategy) do update set "
                    "measured = strategy_stats.measured + 1, "
                    "improved = strategy_stats.improved + :i, updated_at = now()"
                ),
                {"u": event.user_id, "s": outcome.strategy, "i": improved},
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
