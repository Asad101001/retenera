import json
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, text

from retenera_api.agent import RunIn, plan_run
from retenera_core.config import Settings
from retenera_core.events import ReminderDue, make_event
from retenera_core.learning.store import concept_mastery, count_due
from retenera_core.logging import get_logger
from retenera_core.outbox import enqueue

log = get_logger("retenera.ticks")


def run_reminders(conn: Connection, cfg: Settings, now: datetime) -> dict[str, Any]:
    users = conn.execute(text("select id from users")).all()
    created = 0
    for user in users:
        overdue, new = count_due(conn, user.id, now)
        if overdue == 0:
            continue
        bucket = f"{now:%Y-%m-%d}-{now.hour // cfg.reminder_bucket_hours}"
        row = conn.execute(
            text(
                "insert into reminders (user_id, kind, bucket_key, payload) "
                "values (:u, 'due_reviews', :bucket, cast(:payload as jsonb)) "
                "on conflict (user_id, kind, bucket_key) do nothing returning id"
            ),
            {
                "u": user.id,
                "bucket": bucket,
                "payload": json.dumps({"due_count": overdue, "new_count": new}),
            },
        ).one_or_none()
        if row is None:
            continue
        created += 1
        enqueue(
            conn,
            make_event(
                ReminderDue(reminder_id=row.id, due_count=overdue, new_count=new),
                user_id=user.id,
            ),
        )
    return {"users_checked": len(users), "reminders_created": created}


def run_nightly(conn: Connection, cfg: Settings, now: datetime) -> dict[str, Any]:
    users = conn.execute(text("select id from users")).all()
    snapshots = 0
    for user in users:
        for concept in concept_mastery(conn, user.id, now):
            if concept.status == "unseen":
                continue
            snapshots += conn.execute(
                text(
                    "insert into mastery_snapshots (user_id, concept_id, day, mastery) "
                    "values (:u, :c, :day, :m) on conflict do nothing"
                ),
                {
                    "u": user.id,
                    "c": concept.concept_id,
                    "day": now.date(),
                    "m": concept.effective_mastery,
                },
            ).rowcount
    agent_runs = 0
    agent_failures = 0
    for user in users:
        body = RunIn(mode="proactive", idempotency_key=f"nightly-{now:%Y-%m-%d}")
        try:
            with conn.begin_nested():
                planned = plan_run(
                    conn, user.id, now, body, skip_open_duplicates=True, skip_if_empty=True
                )
        except Exception as exc:
            agent_failures += 1
            log.error("nightly_agent_run_failed", user_id=str(user.id), error=str(exc)[:200])
            continue
        if planned is not None and not planned.duplicate:
            agent_runs += 1
    overdue, new = count_due(conn, cfg.default_user_id, now)
    weakest = [
        c.name
        for c in concept_mastery(conn, cfg.default_user_id, now)
        if c.status in {"weak", "learning"}
    ][:3]
    return {
        "snapshots_written": snapshots,
        "agent_runs_created": agent_runs,
        "agent_run_failures": agent_failures,
        "digest": {"due": overdue, "new": new, "weakest": weakest},
    }


TICKS = {"reminders": run_reminders, "nightly": run_nightly}
