from sqlalchemy import Connection, text

from recall_core.events import AttemptSubmitted, Event, MasteryUpdated, make_event
from recall_core.learning.store import rebuild_concept, rebuild_question
from recall_core.logging import get_logger
from recall_core.metrics import LEARNER_UPDATES
from recall_core.outbox import enqueue

log = get_logger("recall.learner")


class LearnerHandler:
    def on_attempt_submitted(self, conn: Connection, event: Event) -> None:
        payload = AttemptSubmitted.model_validate(event.payload)
        schedule = rebuild_question(conn, event.user_id, payload.question_id)
        mastery = rebuild_concept(conn, event.user_id, payload.concept_id)
        conn.execute(
            text(
                "update intervention_outcomes set mastery_after = :m, measured_at = now() "
                "where user_id = :u and concept_id = :c and measured_at is null"
            ),
            {"m": mastery, "u": event.user_id, "c": payload.concept_id},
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
