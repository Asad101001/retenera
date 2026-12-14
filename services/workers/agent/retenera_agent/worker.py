"""Durable Phase 6B agent worker with lease fencing, split TXs, backoff & crash recovery."""

from __future__ import annotations

import json
import os
import platform
import threading
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from retenera_agent.executors import commit_action, prepare_action, run_external_inference
from retenera_core.agent_status import recompute_run_status
from retenera_core.llm import LLMGateway
from retenera_core.logging import get_logger

log = get_logger("retenera.agent")


class LeaseLostError(Exception):
    """Raised when another worker reclaimed this job's lease before completion."""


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
    lease_token: UUID


class AgentWorker:
    def __init__(
        self,
        engine: Engine,
        *,
        gateway: LLMGateway | None = None,
        ml_base_url: str = "http://localhost:8001",
        worker_id: str | None = None,
        lease_seconds: int = 60,
        poll_seconds: float = 0.5,
    ) -> None:
        self.engine = engine
        self.gateway = gateway
        self.ml_base_url = ml_base_url.rstrip("/")
        self.worker_id = worker_id or f"agent-{platform.node() or 'host'}-{os.getpid()}"
        self.lease_seconds = lease_seconds
        self.poll_seconds = poll_seconds

    def sweep_expired_exhausted(self, conn: Connection) -> int:
        """Fail expired running jobs that already exhausted max_attempts."""
        expired = (
            conn.execute(
                text(
                    "select id, action_id, run_id, user_id, action_type "
                    "from agent_jobs "
                    "where status = 'running' and lease_expires_at < now() "
                    "and attempts >= max_attempts "
                    "for update skip locked"
                )
            )
            .mappings()
            .all()
        )
        for row in expired:
            err = "lease expired after final permitted attempt"
            conn.execute(
                text(
                    "update agent_jobs set status = 'failed', last_error = :err, "
                    "lease_owner = null, lease_expires_at = null, lease_token = null, "
                    "updated_at = now() where id = :id"
                ),
                {"err": err, "id": row["id"]},
            )
            conn.execute(
                text(
                    "insert into audit_log (user_id, run_id, action_id, actor, action, detail) "
                    "values (:u, :r, :a, :actor, 'action_failed', cast(:d as jsonb))"
                ),
                {
                    "u": row["user_id"],
                    "r": row["run_id"],
                    "a": row["action_id"],
                    "actor": self.worker_id,
                    "d": json.dumps({"error": err}),
                },
            )
            conn.execute(
                text(
                    "insert into strategy_stats (user_id, strategy, trials, successes) "
                    "values (:u, :strat, 1, 0) "
                    "on conflict (user_id, strategy) do update "
                    "set trials = strategy_stats.trials + 1, updated_at = now()"
                ),
                {"u": row["user_id"], "strat": row["action_type"]},
            )
            recompute_run_status(conn, row["run_id"])
        return len(expired)

    def claim_next(self, conn: Connection) -> ClaimedJob | None:
        """Sweep exhausted expired leases, then claim the next claimable job with a lease token."""
        self.sweep_expired_exhausted(conn)
        row = (
            conn.execute(
                text(
                    "select id from agent_jobs "
                    "where attempts < max_attempts "
                    "and ((status = 'queued' and run_after <= now()) "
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

        token = uuid4()
        claimed = (
            conn.execute(
                text(
                    "update agent_jobs set status = 'running', "
                    "lease_owner = :owner, "
                    "lease_token = :tok, "
                    "lease_expires_at = now() + make_interval(secs => :lease_s), "
                    "attempts = attempts + 1, "
                    "updated_at = now() "
                    "where id = :id "
                    "returning id, action_id, run_id, user_id, action_type, payload, "
                    "attempts, max_attempts, lease_token"
                ),
                {
                    "owner": self.worker_id,
                    "tok": token,
                    "lease_s": self.lease_seconds,
                    "id": row["id"],
                },
            )
            .mappings()
            .one()
        )
        recompute_run_status(conn, claimed["run_id"])
        return ClaimedJob(
            id=claimed["id"],
            action_id=claimed["action_id"],
            run_id=claimed["run_id"],
            user_id=claimed["user_id"],
            action_type=claimed["action_type"],
            payload=dict(claimed["payload"] or {}),
            attempts=int(claimed["attempts"]),
            max_attempts=int(claimed["max_attempts"]),
            lease_token=claimed["lease_token"],
        )

    def renew_lease(self, job_id: UUID, lease_token: UUID) -> bool:
        """Extend the lease for a running job iff owner and lease_token still match."""
        with self.engine.begin() as conn:
            updated = conn.execute(
                text(
                    "update agent_jobs set "
                    "lease_expires_at = now() + make_interval(secs => :lease_s), "
                    "updated_at = now() "
                    "where id = :id and status = 'running' "
                    "and lease_owner = :owner and lease_token = :tok "
                    "and lease_expires_at > now()"
                ),
                {
                    "lease_s": self.lease_seconds,
                    "id": job_id,
                    "owner": self.worker_id,
                    "tok": lease_token,
                },
            ).rowcount
            return bool(updated)

    def _run_heartbeat(
        self, job_id: UUID, lease_token: UUID, stop: threading.Event, lost: threading.Event
    ) -> None:
        interval = max(1.0, self.lease_seconds / 3.0)
        while not stop.wait(interval):
            try:
                if not self.renew_lease(job_id, lease_token):
                    lost.set()
                    return
            except Exception as exc:
                log.warning("lease_renew_failed", job_id=str(job_id), error=str(exc)[:150])

    def process_one(self) -> bool:
        """Claim (TX1), run external inference (no TX), and commit (TX2 with lease fencing)."""
        with self.engine.begin() as conn:
            job = self.claim_next(conn)
            if job is None:
                return False
            prep = prepare_action(
                conn,
                user_id=job.user_id,
                action_id=job.action_id,
                action_type=job.action_type,
                payload=job.payload,
            )

        hb_stop = threading.Event()
        hb_lost = threading.Event()
        hb_thread = threading.Thread(
            target=self._run_heartbeat,
            args=(job.id, job.lease_token, hb_stop, hb_lost),
            daemon=True,
        )
        hb_thread.start()
        try:
            prep = run_external_inference(prep, self.gateway, ml_base_url=self.ml_base_url)
            if hb_lost.is_set():
                raise LeaseLostError(f"lease lost before commit for job {job.id}")
            with self.engine.begin() as conn:
                # Re-verify lease ownership before persisting side effects.
                owned = conn.execute(
                    text(
                        "select 1 from agent_jobs "
                        "where id = :id and status = 'running' and lease_token = :tok "
                        "and lease_expires_at > now() "
                        "for update"
                    ),
                    {"id": job.id, "tok": job.lease_token},
                ).one_or_none()
                if owned is None:
                    raise LeaseLostError(f"lease reclaimed before commit for job {job.id}")
                result = commit_action(
                    conn,
                    user_id=job.user_id,
                    run_id=job.run_id,
                    action_id=job.action_id,
                    prep=prep,
                )
                self._mark_completed(conn, job, result)
            return True
        except LeaseLostError as exc:
            log.warning("agent_job_lease_lost", job_id=str(job.id), error=str(exc))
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
        updated = conn.execute(
            text(
                "update agent_jobs set status = 'completed', result = cast(:res as jsonb), "
                "lease_owner = null, lease_expires_at = null, lease_token = null, "
                "updated_at = now() "
                "where id = :id and status = 'running' and lease_token = :tok "
                "and lease_expires_at > now()"
            ),
            {"res": json.dumps(result), "id": job.id, "tok": job.lease_token},
        ).rowcount
        if not updated:
            raise LeaseLostError(f"lease lost during completion for job {job.id}")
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
        recompute_run_status(conn, job.run_id)

    def _mark_failed(self, conn: Connection, job: ClaimedJob, error: str) -> None:
        exhausted = job.attempts >= job.max_attempts
        next_status = "failed" if exhausted else "queued"
        backoff_s = 0 if exhausted else min(300, 2**job.attempts)
        updated = conn.execute(
            text(
                "update agent_jobs set status = :st, last_error = :err, "
                "lease_owner = null, lease_expires_at = null, lease_token = null, "
                "run_after = now() + make_interval(secs => :backoff_s), "
                "updated_at = now() "
                "where id = :id and status = 'running' and lease_token = :tok "
                "and lease_expires_at > now()"
            ),
            {
                "st": next_status,
                "err": error[:2000],
                "backoff_s": backoff_s,
                "id": job.id,
                "tok": job.lease_token,
            },
        ).rowcount
        if not updated:
            return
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
            recompute_run_status(conn, job.run_id)

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                did_work = self.process_one()
            except Exception as exc:
                log.error("agent_worker_loop_error", error=str(exc)[:200])
                did_work = False
            if not did_work:
                time.sleep(self.poll_seconds)
