"""Durable Phase 6B agent job worker with FOR UPDATE SKIP LOCKED, backoff & lease renewal."""

from __future__ import annotations

import json
import os
import platform
import threading
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, Engine, text

from recall_agent.executors import execute_action
from recall_core.llm import LLMGateway
from recall_core.logging import get_logger

log = get_logger("recall.agent")


@dataclass(slots=True)
class ClaimedJob:
    id: UUID
    action_id: UUID
    run_id: UUID
    user_id: UUID
    action_type: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int


class AgentWorker:
    def __init__(
        self,
        engine: Engine,
        *,
        gateway: LLMGateway | None = None,
        worker_id: str | None = None,
        lease_seconds: int = 60,
        poll_seconds: float = 0.5,
    ) -> None:
        self.engine = engine
        self.gateway = gateway
        self.worker_id = worker_id or f"agent-{platform.node() or 'host'}-{os.getpid()}"
        self.lease_seconds = lease_seconds
        self.poll_seconds = poll_seconds

    def claim_next(self, conn: Connection) -> ClaimedJob | None:
        """Claim one queued job (respecting backoff & attempt cap) or recover an expired lease."""
        row = (
            conn.execute(
                text(
                    "select id from agent_jobs "
                    "where attempts < max_attempts and run_after <= now() "
                    "and (status = 'queued' "
                    "or (status = 'running' and lease_expires_at < now())) "
                    "order by created_at "
                    "for update skip locked limit 1"
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None

        claimed = (
            conn.execute(
                text(
                    "update agent_jobs set status = 'running', "
                    "lease_owner = :owner, "
                    "lease_expires_at = now() + make_interval(secs => :lease_s), "
                    "attempts = attempts + 1, "
                    "updated_at = now() "
                    "where id = :id "
                    "returning id, action_id, run_id, user_id, action_type, payload, "
                    "attempts, max_attempts"
                ),
                {"owner": self.worker_id, "lease_s": self.lease_seconds, "id": row["id"]},
            )
            .mappings()
            .one()
        )
        return ClaimedJob(
            id=claimed["id"],
            action_id=claimed["action_id"],
            run_id=claimed["run_id"],
            user_id=claimed["user_id"],
            action_type=claimed["action_type"],
            payload=dict(claimed["payload"] or {}),
            attempts=int(claimed["attempts"]),
            max_attempts=int(claimed["max_attempts"]),
        )

    def renew_lease(self, job_id: UUID) -> None:
        """Extend the lease for a long-running job still owned by this worker."""
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "update agent_jobs set "
                    "lease_expires_at = now() + make_interval(secs => :lease_s), "
                    "updated_at = now() "
                    "where id = :id and status = 'running' and lease_owner = :owner"
                ),
                {"lease_s": self.lease_seconds, "id": job_id, "owner": self.worker_id},
            )

    def _run_heartbeat(self, job_id: UUID, stop: threading.Event) -> None:
        interval = max(1.0, self.lease_seconds / 3.0)
        while not stop.wait(interval):
            try:
                self.renew_lease(job_id)
            except Exception as exc:
                log.warning("lease_renew_failed", job_id=str(job_id), error=str(exc)[:150])

    def process_one(self) -> bool:
        """Claim and execute a single job. Returns True if a job was processed."""
        with self.engine.begin() as conn:
            job = self.claim_next(conn)
            if job is None:
                return False

        hb_stop = threading.Event()
        hb_thread = threading.Thread(
            target=self._run_heartbeat,
            args=(job.id, hb_stop),
            daemon=True,
        )
        hb_thread.start()
        try:
            with self.engine.begin() as conn:
                result = execute_action(
                    conn,
                    user_id=job.user_id,
                    run_id=job.run_id,
                    action_id=job.action_id,
                    action_type=job.action_type,
                    payload=job.payload,
                    gateway=self.gateway,
                )
                self._mark_completed(conn, job, result)
            return True
        except Exception as exc:
            log.warning(
                "agent_job_failed",
                job_id=str(job.id),
                attempt=job.attempts,
                max_attempts=job.max_attempts,
                error=str(exc)[:200],
            )
            with self.engine.begin() as conn:
                self._mark_failed(conn, job, str(exc))
            return True
        finally:
            hb_stop.set()
            hb_thread.join(timeout=1.0)

    def _mark_completed(self, conn: Connection, job: ClaimedJob, result: dict[str, Any]) -> None:
        conn.execute(
            text(
                "update agent_jobs set status = 'completed', result = cast(:res as jsonb), "
                "lease_owner = null, lease_expires_at = null, updated_at = now() "
                "where id = :id"
            ),
            {"res": json.dumps(result), "id": job.id},
        )
        conn.execute(
            text(
                "update proposed_actions set status = 'executed', executed_at = now() "
                "where id = :aid"
            ),
            {"aid": job.action_id},
        )
        conn.execute(
            text(
                "insert into audit_log (user_id, run_id, action_id, actor, action, detail) "
                "values (:u, :r, :a, :actor, 'action_executed', cast(:d as jsonb))"
            ),
            {
                "u": job.user_id,
                "r": job.run_id,
                "a": job.action_id,
                "actor": self.worker_id,
                "d": json.dumps(result),
            },
        )
        conn.execute(
            text(
                "insert into strategy_stats (user_id, strategy, trials, successes) "
                "values (:u, :strat, 1, 1) "
                "on conflict (user_id, strategy) do update "
                "set trials = strategy_stats.trials + 1, "
                "successes = strategy_stats.successes + 1, updated_at = now()"
            ),
            {"u": job.user_id, "strat": job.action_type},
        )
        self._maybe_finish_run(conn, job.run_id)

    def _mark_failed(self, conn: Connection, job: ClaimedJob, error: str) -> None:
        exhausted = job.attempts >= job.max_attempts
        next_status = "failed" if exhausted else "queued"
        backoff_s = 0 if exhausted else min(300, 2**job.attempts)
        conn.execute(
            text(
                "update agent_jobs set status = :st, last_error = :err, "
                "lease_owner = null, lease_expires_at = null, "
                "run_after = now() + make_interval(secs => :backoff_s), "
                "updated_at = now() "
                "where id = :id"
            ),
            {
                "st": next_status,
                "err": error[:2000],
                "backoff_s": backoff_s,
                "id": job.id,
            },
        )
        if exhausted:
            conn.execute(
                text(
                    "insert into audit_log (user_id, run_id, action_id, actor, action, detail) "
                    "values (:u, :r, :a, :actor, 'action_failed', cast(:d as jsonb))"
                ),
                {
                    "u": job.user_id,
                    "r": job.run_id,
                    "a": job.action_id,
                    "actor": self.worker_id,
                    "d": json.dumps({"error": error[:500]}),
                },
            )
            conn.execute(
                text(
                    "insert into strategy_stats (user_id, strategy, trials, successes) "
                    "values (:u, :strat, 1, 0) "
                    "on conflict (user_id, strategy) do update "
                    "set trials = strategy_stats.trials + 1, updated_at = now()"
                ),
                {"u": job.user_id, "strat": job.action_type},
            )
            conn.execute(
                text(
                    "update agent_runs set status = 'failed', error = :err, "
                    "finished_at = now() where id = :rid and status != 'failed'"
                ),
                {"err": error[:1000], "rid": job.run_id},
            )

    @staticmethod
    def _maybe_finish_run(conn: Connection, run_id: UUID) -> None:
        remaining = conn.execute(
            text(
                "select count(*) from proposed_actions "
                "where run_id = :r and status in ('proposed', 'approved')"
            ),
            {"r": run_id},
        ).scalar_one()
        if int(remaining) == 0:
            conn.execute(
                text(
                    "update agent_runs set status = 'completed', finished_at = now() "
                    "where id = :r and status in ('planned', 'awaiting_approval')"
                ),
                {"r": run_id},
            )

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                did_work = self.process_one()
            except Exception as exc:
                log.error("agent_worker_loop_error", error=str(exc)[:200])
                did_work = False
            if not did_work:
                time.sleep(self.poll_seconds)
