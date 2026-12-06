"""Shared derived state computation for agent_runs."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Connection, text


def recompute_run_status(conn: Connection, run_id: UUID) -> str:
    """Derive and persist agent_runs.status from current proposed_actions and agent_jobs."""
    actions = conn.execute(
        text("select tier, status from proposed_actions where run_id = :r"),
        {"r": run_id},
    ).all()
    if not actions:
        conn.execute(
            text(
                "update agent_runs set status = 'completed', "
                "finished_at = coalesce(finished_at, now()) where id = :r"
            ),
            {"r": run_id},
        )
        return "completed"

    if any(int(a.tier) == 1 and str(a.status) == "proposed" for a in actions):
        conn.execute(
            text(
                "update agent_runs set status = 'awaiting_approval', "
                "finished_at = null where id = :r"
            ),
            {"r": run_id},
        )
        return "awaiting_approval"

    jobs = conn.execute(
        text("select status from agent_jobs where run_id = :r"),
        {"r": run_id},
    ).all()
    if any(str(j.status) in {"queued", "running"} for j in jobs):
        has_running = any(str(j.status) == "running" for j in jobs)
        next_status = "running" if has_running else "planned"
        conn.execute(
            text("update agent_runs set status = :st, finished_at = null where id = :r"),
            {"st": next_status, "r": run_id},
        )
        return next_status

    has_failed = any(str(j.status) == "failed" for j in jobs)
    has_executed = any(str(a.status) == "executed" for a in actions)
    if has_failed and has_executed:
        final_status = "partially_failed"
    elif has_failed:
        final_status = "failed"
    else:
        final_status = "completed"

    conn.execute(
        text(
            "update agent_runs set status = :st, "
            "finished_at = coalesce(finished_at, now()) where id = :r"
        ),
        {"st": final_status, "r": run_id},
    )
    return final_status
