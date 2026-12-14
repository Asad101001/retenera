"""Phase 6 agent API.

Candidate generation is deterministic and closed-world: the planner can only
persist actions returned by the rules below. Execution happens asynchronously in
worker-agent via the durable PostgreSQL `agent_jobs` queue.
"""

import hashlib
import hmac
import json
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text

from retenera_core.agent_status import recompute_run_status

router = APIRouter(prefix="/agent", tags=["agent"])


def _require_internal_token(request: Request, token: str | None) -> None:
    expected = request.app.state.settings.internal_api_token
    if not expected:
        raise HTTPException(503, "internal api token is not configured")
    if not token or not hmac.compare_digest(token, expected):
        raise HTTPException(401, "invalid internal token")


ActionType = Literal[
    "review_concept",
    "generate_quiz",
    "schedule_session",
    "request_material",
]


class RunIn(BaseModel):
    mode: Literal["proactive", "conversational"] = "proactive"
    request: str = Field(default="", max_length=2000)
    available_minutes: int = Field(default=30, ge=5, le=240)
    idempotency_key: str = Field(min_length=8, max_length=128)


REJECTION_COOLDOWN_DAYS = 7


class CandidateOut(BaseModel):
    candidate_key: str
    action_type: ActionType
    payload: dict[str, Any]
    tier: int
    priority: float
    estimated_minutes: int = 5
    reason: str


class RunOut(BaseModel):
    run_id: UUID
    status: str
    candidates: list[CandidateOut]
    duplicate: bool = False


class DecisionIn(BaseModel):
    decision: Literal["approve", "reject"]


class ActionOut(BaseModel):
    action_id: UUID
    status: str
    tier: int


def _priority(urgency: float, mastery: float, weight: float = 1.0) -> float:
    return round(max(0.0, urgency) * (1.0 - min(1.0, max(0.0, mastery))) * weight, 6)


_WEIGHT_FLOOR = 0.25


def _action_success_weights(conn: Any, user_id: UUID) -> dict[str, float]:
    """Per-strategy planner weights (smoothed, not a full bandit).

    The weight follows measured learning outcomes (``improved`` of ``measured``). Strategies
    whose actions have not been studied yet have no measured outcomes and stay neutral (1.0).
    Execution reliability can only lower a weight, never raise it, so repeated failures are
    penalised without rewarding actions that merely ran.
    """
    rows = conn.execute(
        text(
            "select strategy, trials, successes, measured, improved "
            "from strategy_stats where user_id = :u"
        ),
        {"u": user_id},
    ).all()
    weights: dict[str, float] = {}
    for r in rows:
        outcome_rate = (int(r.improved) + 1.0) / (int(r.measured) + 2.0)
        reliability = min(1.0, 2.0 * (int(r.successes) + 1.0) / (int(r.trials) + 2.0))
        weights[str(r.strategy)] = max(_WEIGHT_FLOOR, (0.8 + 0.4 * outcome_rate) * reliability)
    return weights


def _estimate_session_minutes(question_count: int, avg_difficulty: float) -> int:
    per_question = 1.5 + max(1.0, min(5.0, avg_difficulty)) * 0.35
    return max(5, int(round(question_count * per_question)))


def generate_candidates(
    conn: Any,
    user_id: UUID,
    now: datetime,
    *,
    request_text: str = "",
    mode: str = "proactive",
    exclude_open: bool = False,
    available_minutes: int = 30,
) -> list[CandidateOut]:
    """Generate a bounded set of typed candidates using database facts only."""
    candidates: list[CandidateOut] = []
    req_terms = {t.lower() for t in request_text.split() if len(t) >= 3}
    strat_weights = _action_success_weights(conn, user_id)

    weak = conn.execute(
        text(
            "select c.id, c.name, coalesce(ls.mastery, 0) as mastery, "
            "coalesce(ls.attempt_count, 0) as attempts "
            "from concepts c left join learner_state ls "
            "on ls.user_id = c.user_id and ls.concept_id = c.id "
            "where c.user_id = :u and exists ("
            "select 1 from questions q where q.user_id = c.user_id "
            "and q.concept_id = c.id and q.grounded is true) "
            "order by coalesce(ls.mastery, 0), c.name limit 50"
        ),
        {"u": user_id},
    ).all()
    for row in weak:
        mastery = float(row.mastery)
        attempts = int(row.attempts)
        if mastery < 0.65 and attempts > 0:
            name_l = str(row.name).lower()
            boost = 0.5 if req_terms and any(t in name_l for t in req_terms) else 0.0
            w = strat_weights.get("review_concept", 1.0)
            est_mins = 5
            if est_mins > available_minutes:
                continue
            candidates.append(
                CandidateOut(
                    candidate_key=f"review:{row.id}",
                    action_type="review_concept",
                    payload={"concept_id": str(row.id), "concept_name": row.name},
                    tier=0,
                    priority=round(_priority(1.0, mastery, 1.2 * w) + boost, 6),
                    estimated_minutes=est_mins,
                    reason=(
                        f"Mastery on '{row.name}' is {round(mastery * 100)}% (below 65% target) "
                        f"after {attempts} attempt(s); ~{est_mins} min review (weight {w:.2f}x)."
                    ),
                )
            )

    due = conn.execute(
        text(
            "select q.concept_id, c.name, count(*) as due_count, "
            "coalesce(avg(q.difficulty), 3.0) as avg_diff, "
            "coalesce(max(ls.mastery), 0.25) as mastery "
            "from question_schedule s join questions q on q.id = s.question_id "
            "join concepts c on c.id = q.concept_id "
            "left join learner_state ls on ls.user_id = c.user_id and ls.concept_id = c.id "
            "where s.user_id = :u and q.user_id = :u and c.user_id = :u "
            "and s.due_at <= :now and q.grounded is true "
            "group by q.concept_id, c.name order by due_count desc, c.name limit 20"
        ),
        {"u": user_id, "now": now},
    ).all()
    for row in due:
        raw_due = int(row.due_count)
        avg_diff = float(getattr(row, "avg_diff", 3.0))
        mastery = float(getattr(row, "mastery", 0.25))
        per_q = 1.5 + max(1.0, min(5.0, avg_diff)) * 0.35
        max_fit_questions = int(available_minutes // per_q)
        if max_fit_questions < 1:
            continue
        fit_questions = min(raw_due, max_fit_questions, 10)
        est_mins = _estimate_session_minutes(fit_questions, avg_diff)
        if est_mins > available_minutes:
            continue
        name_l = str(row.name).lower()
        boost = 0.5 if req_terms and any(t in name_l for t in req_terms) else 0.0
        w = strat_weights.get("schedule_session", 1.0)
        due_factor = min(2.0, 1.0 + fit_questions / 10.0)
        candidates.append(
            CandidateOut(
                candidate_key=f"session:{row.concept_id}",
                action_type="schedule_session",
                payload={
                    "concept_id": str(row.concept_id),
                    "concept_name": row.name,
                    "due_questions": fit_questions,
                    "estimated_minutes": est_mins,
                },
                tier=1,
                priority=round(_priority(1.0, mastery, due_factor * w) + boost, 6),
                estimated_minutes=est_mins,
                reason=(
                    f"{fit_questions} of {raw_due} due question(s) on '{row.name}' "
                    f"(mastery {round(mastery * 100)}%, avg difficulty {avg_diff:.1f}/5) "
                    f"fit into ~{est_mins} min (weight {w:.2f}x)."
                ),
            )
        )

    missing = conn.execute(
        text(
            "select c.id, c.name from concepts c where c.user_id = :u and not exists "
            "(select 1 from questions q where q.user_id = c.user_id and q.concept_id = c.id "
            "and q.grounded is true) "
            "order by c.created_at limit 20"
        ),
        {"u": user_id},
    ).all()
    for row in missing:
        est_mins = 5
        if est_mins > available_minutes:
            continue
        name_l = str(row.name).lower()
        boost = 0.5 if req_terms and any(t in name_l for t in req_terms) else 0.0
        w = strat_weights.get("generate_quiz", 1.0)
        candidates.append(
            CandidateOut(
                candidate_key=f"quiz:{row.id}",
                action_type="generate_quiz",
                payload={"concept_id": str(row.id), "concept_name": row.name},
                tier=0,
                priority=round(0.5 * w + boost, 6),
                estimated_minutes=est_mins,
                reason=(
                    f"New concept '{row.name}' has 0 grounded questions yet; "
                    f"~{est_mins} min to generate and prime active recall (weight {w:.2f}x)."
                ),
            )
        )

    if mode == "conversational" and req_terms:
        all_concepts = conn.execute(
            text("select id, name from concepts where user_id = :u limit 200"),
            {"u": user_id},
        ).all()
        topic_exists = any(any(t in str(c.name).lower() for t in req_terms) for c in all_concepts)
        if not topic_exists:
            topic = request_text.strip()[:120]
            key_hash = hashlib.sha256(topic.lower().encode()).hexdigest()[:12]
            candidates.append(
                CandidateOut(
                    candidate_key=f"material:{key_hash}",
                    action_type="request_material",
                    payload={
                        "topic": topic,
                        "reason": "No matching concepts found for conversational study request.",
                    },
                    tier=0,
                    priority=0.85,
                    estimated_minutes=5,
                    reason=f"Requested topic '{topic}' is not yet covered in your knowledge base.",
                )
            )

    cooldown_cutoff = now - timedelta(days=REJECTION_COOLDOWN_DAYS)
    suppressed_keys: set[str] = set()
    if candidates:
        suppressed_keys.update(
            str(r.candidate_key)
            for r in conn.execute(
                text(
                    "select candidate_key from proposed_actions "
                    "where user_id = :u and status = 'rejected' and decision_at >= :cutoff"
                ),
                {"u": user_id, "cutoff": cooldown_cutoff},
            )
        )
    if exclude_open:
        suppressed_keys.update(
            str(r.candidate_key)
            for r in conn.execute(
                text(
                    "select candidate_key from proposed_actions "
                    "where user_id = :u and status in ('proposed', 'approved')"
                ),
                {"u": user_id},
            )
        )
    if suppressed_keys:
        candidates = [c for c in candidates if c.candidate_key not in suppressed_keys]

    candidates.sort(key=lambda item: (-item.priority, item.candidate_key))

    review_bucket = [
        c for c in candidates if c.action_type in {"review_concept", "schedule_session"}
    ]
    new_bucket = [
        c for c in candidates if c.action_type not in {"review_concept", "schedule_session"}
    ]
    balanced: list[CandidateOut] = []
    while (review_bucket or new_bucket) and len(balanced) < 8:
        for _ in range(2):
            if review_bucket and len(balanced) < 8:
                balanced.append(review_bucket.pop(0))
        if new_bucket and len(balanced) < 8:
            balanced.append(new_bucket.pop(0))
    return balanced


def _enqueue_job(
    conn: Any,
    action_id: UUID,
    run_id: UUID,
    user_id: UUID,
    action_type: str,
    payload: dict[str, Any],
) -> None:
    conn.execute(
        text(
            "insert into agent_jobs (action_id, run_id, user_id, action_type, payload) "
            "values (:aid, :rid, :u, :atype, cast(:payload as jsonb)) "
            "on conflict (action_id) do nothing"
        ),
        {
            "aid": action_id,
            "rid": run_id,
            "u": user_id,
            "atype": action_type,
            "payload": json.dumps(payload),
        },
    )


def _audit(
    conn: Any,
    user_id: UUID,
    run_id: UUID,
    action_id: UUID | None,
    actor: str,
    action: str,
    detail: dict[str, Any],
) -> None:
    conn.execute(
        text(
            "insert into audit_log (user_id, run_id, action_id, actor, action, detail) "
            "values (:u, :r, :a, :actor, :action, cast(:detail as jsonb))"
        ),
        {
            "u": user_id,
            "r": run_id,
            "a": action_id,
            "actor": actor,
            "action": action,
            "detail": json.dumps(detail),
        },
    )


def plan_run(
    conn: Any,
    user_id: UUID,
    now: datetime,
    body: RunIn,
    *,
    skip_open_duplicates: bool = False,
    skip_if_empty: bool = False,
) -> RunOut | None:
    """Observe, plan and enqueue one agent run inside the caller's transaction.

    Idempotent per ``(user_id, body.idempotency_key)``. With ``skip_if_empty`` no run is
    created when there is nothing to propose (returns None); with ``skip_open_duplicates``
    candidates that already have an unresolved proposed/approved action are not re-proposed.
    """
    conn.execute(
        text("select pg_advisory_xact_lock(hashtext(:lock_key))"),
        {"lock_key": f"{user_id}:{body.idempotency_key}"},
    )
    existing = conn.execute(
        text(
            "select id, status, input, plan from agent_runs "
            "where user_id = :u and idempotency_key = :k"
        ),
        {"u": user_id, "k": body.idempotency_key},
    ).one_or_none()
    if existing is not None:
        if existing.input != body.model_dump():
            raise HTTPException(
                409,
                "idempotency_key already used with a different request payload",
            )
        return RunOut(
            run_id=existing.id,
            status=existing.status,
            candidates=[CandidateOut.model_validate(item) for item in (existing.plan or [])],
            duplicate=True,
        )

    run_id = uuid4()
    observation = conn.execute(
        text(
            "select (select count(*) from question_schedule s "
            "join questions q on q.id = s.question_id "
            "where s.user_id = :u and q.user_id = :u and q.grounded is true "
            "and s.due_at <= :now) as due, "
            "(select count(*) from concepts where user_id = :u) as concepts, "
            "(select count(*) from proposed_actions where user_id = :u "
            "and status = 'proposed' and tier = 1) as pending_approvals"
        ),
        {"u": user_id, "now": now},
    ).one()
    all_candidates = generate_candidates(
        conn,
        user_id,
        now,
        request_text=body.request,
        mode=body.mode,
        exclude_open=skip_open_duplicates,
        available_minutes=body.available_minutes,
    )
    selected: list[CandidateOut] = []
    remaining_minutes = body.available_minutes
    for cand in all_candidates:
        if len(selected) >= 5:
            break
        if cand.estimated_minutes <= remaining_minutes:
            selected.append(cand)
            remaining_minutes -= cand.estimated_minutes
    if not selected and skip_if_empty:
        return None
    initial_status = "awaiting_approval" if any(item.tier == 1 for item in selected) else "planned"
    conn.execute(
        text(
            "insert into agent_runs (id, user_id, mode, status, input, observation, plan, "
            "rationale, idempotency_key) values (:id, :u, :mode, :status, "
            "cast(:input as jsonb), cast(:observation as jsonb), cast(:plan as jsonb), "
            ":rationale, :key)"
        ),
        {
            "id": run_id,
            "u": user_id,
            "mode": body.mode,
            "status": initial_status,
            "input": json.dumps(body.model_dump()),
            "observation": json.dumps(
                {
                    "due": int(observation.due),
                    "concepts": int(observation.concepts),
                    "pending_approvals": int(observation.pending_approvals),
                    "observed_at": now.isoformat(),
                }
            ),
            "plan": json.dumps([item.model_dump() for item in selected]),
            "rationale": "Selected from deterministic, ownership-scoped candidates.",
            "key": body.idempotency_key,
        },
    )
    conn.execute(
        text(
            "insert into agent_steps (run_id, step_no, node, status, input, output) "
            "values (:r, 1, 'observe', 'completed', cast(:input as jsonb), '{}'::jsonb), "
            "(:r, 2, 'generate_candidates', 'completed', '{}'::jsonb, cast(:output as jsonb)), "
            "(:r, 3, 'plan', 'completed', '{}'::jsonb, cast(:plan as jsonb))"
        ),
        {
            "r": run_id,
            "input": json.dumps(body.model_dump()),
            "output": json.dumps({"candidate_count": len(all_candidates)}),
            "plan": json.dumps([item.model_dump() for item in selected]),
        },
    )
    for item in selected:
        action_id = uuid4()
        idem = hashlib.sha256(f"{run_id}:{item.candidate_key}".encode()).hexdigest()
        conn.execute(
            text(
                "insert into proposed_actions (id, run_id, user_id, candidate_key, "
                "action_type, payload, tier, priority, status, idempotency_key) "
                "values (:id, :run, :u, :key, :type, cast(:payload as jsonb), "
                ":tier, :priority, :status, :idem)"
            ),
            {
                "id": action_id,
                "run": run_id,
                "u": user_id,
                "key": item.candidate_key,
                "type": item.action_type,
                "payload": json.dumps(item.payload),
                "tier": item.tier,
                "priority": item.priority,
                # Tier 0 is pre-authorized (queued for worker execution, not yet executed).
                "status": "approved" if item.tier == 0 else "proposed",
                "idem": idem,
            },
        )
        if item.tier == 0:
            _enqueue_job(conn, action_id, run_id, user_id, item.action_type, item.payload)
        _audit(
            conn,
            user_id,
            run_id,
            action_id,
            "agent",
            "candidate_created",
            {"candidate_key": item.candidate_key, "tier": item.tier, "priority": item.priority},
        )
    status = recompute_run_status(conn, run_id)
    return RunOut(run_id=run_id, status=status, candidates=selected)


@router.post("/runs", response_model=RunOut, status_code=202)
def create_run(body: RunIn, request: Request) -> RunOut:
    cfg = request.app.state.settings
    user_id = cfg.default_user_id
    now = request.app.state.clock()
    with request.app.state.engine.begin() as conn:
        out = plan_run(conn, user_id, now, body)
    assert out is not None
    return out


@router.get("/runs")
def list_runs(request: Request, limit: int = 10) -> list[dict[str, Any]]:
    user_id = request.app.state.settings.default_user_id
    with request.app.state.engine.connect() as conn:
        rows = conn.execute(
            text(
                "select id, mode, status, input, started_at "
                "from agent_runs where user_id = :u order by started_at desc limit :lim"
            ),
            {"u": user_id, "lim": max(1, min(limit, 50))},
        ).all()
    out: list[dict[str, Any]] = []
    for r in rows:
        inp = r.input if isinstance(r.input, dict) else {}
        out.append(
            {
                "id": str(r.id),
                "mode": r.mode,
                "status": r.status,
                "request_text": str(inp.get("request", "")),
                "available_minutes": int(inp.get("available_minutes", 20)),
                "created_at": r.started_at.isoformat() if r.started_at else "",
            }
        )
    return out


@router.get("/runs/{run_id}")
def get_run(run_id: UUID, request: Request) -> dict[str, Any]:
    user_id = request.app.state.settings.default_user_id
    with request.app.state.engine.connect() as conn:
        row = (
            conn.execute(
                text(
                    "select id, mode, status, input, observation, plan, rationale, error, "
                    "started_at, finished_at from agent_runs where id = :id and user_id = :u"
                ),
                {"id": run_id, "u": user_id},
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise HTTPException(404, "agent run not found")
        actions = (
            conn.execute(
                text(
                    "select id, action_type, payload, tier, priority, status, decision_at, "
                    "executed_at from proposed_actions where run_id = :r and user_id = :u "
                    "order by priority desc, created_at"
                ),
                {"r": run_id, "u": user_id},
            )
            .mappings()
            .all()
        )
        jobs = (
            conn.execute(
                text(
                    "select id, action_id, action_type, status, attempts, max_attempts, "
                    "lease_owner, lease_expires_at, last_error, result, updated_at "
                    "from agent_jobs where run_id = :r and user_id = :u order by created_at"
                ),
                {"r": run_id, "u": user_id},
            )
            .mappings()
            .all()
        )
    return {
        "run": dict(row),
        "actions": [dict(item) for item in actions],
        "jobs": [dict(item) for item in jobs],
    }


@router.post("/actions/{action_id}/decision", response_model=ActionOut)
def decide_action(action_id: UUID, body: DecisionIn, request: Request) -> ActionOut:
    _require_internal_token(request, request.headers.get("x-retenera-internal-token"))
    user_id = request.app.state.settings.default_user_id
    with request.app.state.engine.begin() as conn:
        row = conn.execute(
            text(
                "select id, run_id, tier, status, action_type, payload from proposed_actions "
                "where id = :id and user_id = :u for update"
            ),
            {"id": action_id, "u": user_id},
        ).one_or_none()
        if row is None:
            raise HTTPException(404, "proposed action not found")
        if row.tier != 1:
            raise HTTPException(409, "only Tier 1 actions require a human decision")
        if row.status != "proposed":
            raise HTTPException(409, f"action is already {row.status}")
        status = "approved" if body.decision == "approve" else "rejected"
        conn.execute(
            text(
                "update proposed_actions set status = :status, decision_at = now() where id = :id"
            ),
            {"status": status, "id": action_id},
        )
        if status == "approved":
            _enqueue_job(
                conn,
                action_id,
                row.run_id,
                user_id,
                row.action_type,
                dict(row.payload or {}),
            )
        _audit(
            conn,
            user_id,
            row.run_id,
            action_id,
            "user",
            f"action_{body.decision}d",
            {"action_type": row.action_type},
        )
        recompute_run_status(conn, row.run_id)
    return ActionOut(action_id=action_id, status=status, tier=int(row.tier))


def _approval_reason(action_type: str, payload: dict[str, Any]) -> str:
    explicit = payload.get("reason")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    target = (
        payload.get("concept_name") or payload.get("topic") or payload.get("title") or "this topic"
    )
    if action_type == "generate_quiz":
        count = payload.get("question_count") or payload.get("count") or 3
        return f"Generate {count} new practice flashcards for {target}."
    if action_type == "request_material":
        return f"Source additional study notes to fill knowledge gaps on {target}."
    if action_type == "schedule_session":
        mins = payload.get("estimated_minutes") or 10
        return f"Schedule a focused {mins}-minute review session for {target}."
    return f"Recommended follow-up action for {target}."


@router.get("/approvals")
def pending_approvals(request: Request) -> list[dict[str, Any]]:
    _require_internal_token(request, request.headers.get("x-retenera-internal-token"))
    user_id = request.app.state.settings.default_user_id
    with request.app.state.engine.connect() as conn:
        rows = (
            conn.execute(
                text(
                    "select id, run_id, action_type, payload, priority, created_at "
                    "from proposed_actions where user_id = :u and tier = 1 and status = 'proposed' "
                    "order by priority desc, created_at"
                ),
                {"u": user_id},
            )
            .mappings()
            .all()
        )
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        raw_payload = item.get("payload")
        payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
        item["reason"] = _approval_reason(str(item.get("action_type", "")), payload)
        out.append(item)
    return out


_SESSION_SELECT = (
    "select s.id, s.concept_id, c.name as concept_name, s.due_questions, "
    "s.estimated_minutes, s.scheduled_for, s.status, s.started_at, s.completed_at, "
    "s.cancelled_at, "
    "coalesce((select count(*) from study_session_items si where si.session_id = s.id), 0) "
    "as total_items, "
    "coalesce((select count(distinct a.question_id) from attempts a "
    "join study_session_items si on si.session_id = s.id and si.question_id = a.question_id "
    "where a.session_id = s.id and a.user_id = s.user_id), 0) as answered_items, "
    "coalesce((select array_agg(si.question_id order by si.seq) "
    "from study_session_items si where si.session_id = s.id), '{}') "
    "as question_ids "
    "from study_sessions s "
    "join concepts c on c.id = s.concept_id and c.user_id = s.user_id "
)


def _format_session_row(row: Any) -> dict[str, Any]:
    item = dict(row)
    total = int(item.get("total_items") or 0)
    answered = int(item.get("answered_items") or 0)
    item["total_items"] = total
    item["answered_items"] = answered
    item["remaining_items"] = max(0, total - answered)
    return item


@router.get("/sessions")
def list_sessions(request: Request) -> list[dict[str, Any]]:
    user_id = request.app.state.settings.default_user_id
    with request.app.state.engine.connect() as conn:
        rows = (
            conn.execute(
                text(
                    _SESSION_SELECT + "where s.user_id = :u order by s.scheduled_for desc limit 50"
                ),
                {"u": user_id},
            )
            .mappings()
            .all()
        )
    return [_format_session_row(row) for row in rows]


@router.get("/sessions/{session_id}")
def get_session(session_id: UUID, request: Request) -> dict[str, Any]:
    user_id = request.app.state.settings.default_user_id
    with request.app.state.engine.connect() as conn:
        row = (
            conn.execute(
                text(_SESSION_SELECT + "where s.id = :id and s.user_id = :u"),
                {"id": session_id, "u": user_id},
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise HTTPException(404, "study session not found")
    return _format_session_row(row)


@router.post("/sessions/{session_id}/complete")
def complete_session(session_id: UUID, request: Request) -> dict[str, Any]:
    user_id = request.app.state.settings.default_user_id
    now = request.app.state.clock()
    with request.app.state.engine.begin() as conn:
        sess = conn.execute(
            text(
                "select id, status from study_sessions where id = :id and user_id = :u for update"
            ),
            {"id": session_id, "u": user_id},
        ).one_or_none()
        if sess is None:
            raise HTTPException(404, "study session not found")
        if sess.status == "completed":
            return {"session_id": str(sess.id), "status": "completed"}
        if sess.status not in {"scheduled", "in_progress"}:
            raise HTTPException(409, f"study session is already {sess.status}")

        counts = conn.execute(
            text(
                "select "
                "(select count(*) from study_session_items si where si.session_id = :sid) "
                "as total_items, "
                "(select count(distinct a.question_id) from attempts a "
                " join study_session_items si "
                " on si.session_id = a.session_id and si.question_id = a.question_id "
                " where a.session_id = :sid and a.user_id = :u) as answered_items"
            ),
            {"sid": session_id, "u": user_id},
        ).one()
        total_items = int(counts.total_items or 0)
        answered_items = int(counts.answered_items or 0)
        if total_items == 0:
            raise HTTPException(409, "cannot complete study session with no assigned items")
        if answered_items < total_items:
            raise HTTPException(
                409,
                f"cannot complete study session: {total_items - answered_items} of "
                f"{total_items} item(s) unanswered",
            )

        row = conn.execute(
            text(
                "update study_sessions set status = 'completed', "
                "started_at = coalesce(started_at, :now), completed_at = :now, "
                "completed_by_attempt_id = ("
                "  select a.id from attempts a "
                "  where a.session_id = :id and a.user_id = :u "
                "  order by a.answered_at desc, a.id desc limit 1"
                ") "
                "where id = :id and user_id = :u "
                "returning id, status"
            ),
            {"id": session_id, "u": user_id, "now": now},
        ).one()
    return {"session_id": str(row.id), "status": row.status}


@router.post("/sessions/{session_id}/cancel")
def cancel_session(session_id: UUID, request: Request) -> dict[str, Any]:
    user_id = request.app.state.settings.default_user_id
    now = request.app.state.clock()
    with request.app.state.engine.begin() as conn:
        row = conn.execute(
            text(
                "update study_sessions set status = 'cancelled', cancelled_at = :now "
                "where id = :id and user_id = :u "
                "and status in ('scheduled', 'in_progress', 'abandoned') "
                "returning id, status"
            ),
            {"id": session_id, "u": user_id, "now": now},
        ).one_or_none()
        if row is None:
            raise HTTPException(404, "cancellable study session not found")
        conn.execute(
            text(
                "update intervention_outcomes "
                "set mastery_after = mastery_before, delta_mastery = 0.0, "
                "measured_at = :now, attribution_type = 'session_cancelled' "
                "where user_id = :u and session_id = :sid and measured_at is null"
            ),
            {"now": now, "u": user_id, "sid": session_id},
        )
    return {"session_id": str(row.id), "status": row.status}


@router.post("/sessions/{session_id}/abandon")
def abandon_session(session_id: UUID, request: Request) -> dict[str, Any]:
    user_id = request.app.state.settings.default_user_id
    with request.app.state.engine.begin() as conn:
        row = conn.execute(
            text(
                "update study_sessions set status = 'abandoned' "
                "where id = :id and user_id = :u and status in ('scheduled', 'in_progress') "
                "returning id, status"
            ),
            {"id": session_id, "u": user_id},
        ).one_or_none()
        if row is None:
            raise HTTPException(404, "active study session not found")
    return {"session_id": str(row.id), "status": row.status}


@router.post("/sessions/{session_id}/resume")
def resume_session(session_id: UUID, request: Request) -> dict[str, Any]:
    user_id = request.app.state.settings.default_user_id
    with request.app.state.engine.begin() as conn:
        row = conn.execute(
            text(
                "update study_sessions set status = 'in_progress', "
                "started_at = coalesce(started_at, now()) "
                "where id = :id and user_id = :u "
                "and status in ('scheduled', 'in_progress', 'abandoned') "
                "returning id, status"
            ),
            {"id": session_id, "u": user_id},
        ).one_or_none()
        if row is None:
            raise HTTPException(404, "resumable study session not found")
    return {"session_id": str(row.id), "status": row.status}


@router.get("/outcomes")
def list_outcomes(request: Request, limit: int = 50) -> list[dict[str, Any]]:
    user_id = request.app.state.settings.default_user_id
    with request.app.state.engine.connect() as conn:
        rows = (
            conn.execute(
                text(
                    "select io.id, io.action_id, io.strategy, io.concept_id, "
                    "c.name as concept_name, io.session_id, io.question_id, "
                    "io.attributed_attempt_id, io.attribution_type, "
                    "io.mastery_before, io.mastery_after, io.delta_mastery, "
                    "io.created_at, io.measured_at "
                    "from intervention_outcomes io "
                    "left join concepts c on c.id = io.concept_id "
                    "where io.user_id = :u order by io.created_at desc limit :lim"
                ),
                {"u": user_id, "lim": max(1, min(limit, 100))},
            )
            .mappings()
            .all()
        )
    return [dict(row) for row in rows]


@router.get("/material-requests")
def list_material_requests(request: Request) -> list[dict[str, Any]]:
    user_id = request.app.state.settings.default_user_id
    with request.app.state.engine.connect() as conn:
        rows = (
            conn.execute(
                text(
                    "select id, topic, reason, status, created_at from material_requests "
                    "where user_id = :u order by created_at desc limit 50"
                ),
                {"u": user_id},
            )
            .mappings()
            .all()
        )
    return [dict(row) for row in rows]
