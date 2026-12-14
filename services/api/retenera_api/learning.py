import hmac
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from retenera_api.ticks import TICKS
from retenera_core.config import Settings
from retenera_core.events import AttemptSubmitted, make_event
from retenera_core.learning.store import concept_mastery, count_due, due_questions
from retenera_core.logging import get_logger
from retenera_core.metrics import ATTEMPTS
from retenera_core.metrics import TICKS as TICK_COUNTER
from retenera_core.outbox import enqueue

log = get_logger("retenera.learning")
router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))


class DueOut(BaseModel):
    question_id: UUID
    concept_id: UUID
    concept_name: str
    prompt: str
    answer: str
    difficulty: int
    due_at: datetime | None
    is_new: bool


class AttemptIn(BaseModel):
    question_id: UUID
    grade: int = Field(ge=0, le=5)
    latency_ms: int | None = Field(default=None, ge=0)
    attempt_id: UUID | None = None
    session_id: UUID | None = None


class AttemptOut(BaseModel):
    attempt_id: UUID
    duplicate: bool


class MasteryOut(BaseModel):
    concept_id: UUID
    name: str
    mastery: float
    raw_mastery: float
    attempts: int
    correct: int
    last_attempt_at: datetime | None
    status: str


class SummaryOut(BaseModel):
    due: int
    new_available: int
    concepts_total: int
    concepts_weak: int
    average_mastery: float
    attempts_today: int


class TickIn(BaseModel):
    key: str = Field(min_length=1, max_length=64)


class ReminderOut(BaseModel):
    id: UUID
    user_id: UUID
    kind: str
    bucket_key: str
    text: str
    created_at: datetime


def _cfg(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _now(request: Request) -> datetime:
    now: datetime = request.app.state.clock()
    return now


def require_internal(
    request: Request,
    x_retenera_internal_token: Annotated[str | None, Header()] = None,
) -> None:
    expected = _cfg(request).internal_api_token
    if not expected:
        raise HTTPException(503, "internal api token is not configured")
    if not x_retenera_internal_token or not hmac.compare_digest(
        x_retenera_internal_token, expected
    ):
        raise HTTPException(401, "invalid internal token")


@router.get("/review", response_class=HTMLResponse)
def review_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "review.html")


@router.get("/due", response_model=list[DueOut])
def get_due(
    request: Request,
    limit: int = 10,
    max_new: int | None = None,
    session_id: UUID | None = None,
) -> list[DueOut]:
    cfg = _cfg(request)
    limit = max(1, min(limit, 50))
    max_new = cfg.new_cards_per_request if max_new is None else max(0, min(max_new, limit))
    with request.app.state.engine.connect() as conn:
        if session_id is not None:
            session_row = conn.execute(
                text(
                    "select id, concept_id, status from study_sessions "
                    "where id = :sid and user_id = :u"
                ),
                {"sid": session_id, "u": cfg.default_user_id},
            ).one_or_none()
            if session_row is None:
                raise HTTPException(404, "study session not found")
            if session_row.status in {"completed", "cancelled", "abandoned"}:
                raise HTTPException(409, f"study session is {session_row.status}")
            unverified_items = conn.execute(
                text(
                    "select count(*) from study_session_items si "
                    "join questions q on q.id = si.question_id "
                    "where si.session_id = :sid and q.grounded is not true"
                ),
                {"sid": session_id},
            ).scalar_one()
            if unverified_items:
                raise HTTPException(
                    409,
                    f"study session contains {unverified_items} unverified legacy question(s); "
                    "cancel it and schedule a new session",
                )
            session_rows = conn.execute(
                text(
                    "select q.id as question_id, q.concept_id, c.name as concept_name, "
                    "q.prompt, q.answer, q.difficulty, s.due_at, (s.question_id is null) as is_new "
                    "from study_session_items si "
                    "join questions q on q.id = si.question_id and q.user_id = :u "
                    "join concepts c on c.id = q.concept_id and c.user_id = :u "
                    "left join question_schedule s on s.question_id = q.id and s.user_id = :u "
                    "where si.session_id = :sid and q.grounded is true "
                    "and not exists ("
                    "  select 1 from attempts a "
                    "  where a.user_id = :u and a.session_id = :sid and a.question_id = q.id"
                    ") "
                    "order by si.seq asc limit :lim"
                ),
                {
                    "sid": session_id,
                    "u": cfg.default_user_id,
                    "lim": limit,
                },
            ).all()
            return [
                DueOut(
                    question_id=r.question_id,
                    concept_id=r.concept_id,
                    concept_name=r.concept_name,
                    prompt=r.prompt,
                    answer=r.answer,
                    difficulty=r.difficulty,
                    due_at=r.due_at,
                    is_new=r.is_new,
                )
                for r in session_rows
            ]
        rows = due_questions(conn, cfg.default_user_id, _now(request), limit, max_new)
    return [
        DueOut(
            question_id=r.question_id,
            concept_id=r.concept_id,
            concept_name=r.concept_name,
            prompt=r.prompt,
            answer=r.answer,
            difficulty=r.difficulty,
            due_at=r.due_at,
            is_new=r.is_new,
        )
        for r in rows
    ]


@router.post("/attempts", response_model=AttemptOut, status_code=202)
def submit_attempt(body: AttemptIn, request: Request) -> Any:
    cfg = _cfg(request)
    attempt_id = body.attempt_id or uuid4()
    with request.app.state.engine.begin() as conn:
        question = conn.execute(
            text(
                "select concept_id from questions where id = :q and user_id = :u "
                "and grounded is true"
            ),
            {"q": body.question_id, "u": cfg.default_user_id},
        ).one_or_none()
        if question is None:
            raise HTTPException(404, "question not found")
        existing = conn.execute(
            text(
                "select question_id, user_id, session_id, grade, latency_ms "
                "from attempts where id = :id"
            ),
            {"id": attempt_id},
        ).one_or_none()
        if existing is not None:
            if (
                existing.question_id != body.question_id
                or existing.user_id != cfg.default_user_id
                or existing.session_id != body.session_id
                or existing.grade != body.grade
                or existing.latency_ms != body.latency_ms
            ):
                raise HTTPException(409, "attempt_id already used for a different attempt")
            return JSONResponse(
                AttemptOut(attempt_id=attempt_id, duplicate=True).model_dump(mode="json"),
                status_code=200,
            )
        if body.session_id is not None:
            sess = conn.execute(
                text(
                    "select id, status from study_sessions "
                    "where id = :sid and user_id = :u for update"
                ),
                {"sid": body.session_id, "u": cfg.default_user_id},
            ).one_or_none()
            if sess is None:
                raise HTTPException(404, "study session not found")
            if sess.status not in {"scheduled", "in_progress"}:
                raise HTTPException(409, f"study session is already {sess.status}")
            in_session = conn.execute(
                text(
                    "select 1 from study_session_items where session_id = :sid and question_id = :q"
                ),
                {"sid": body.session_id, "q": body.question_id},
            ).one_or_none()
            if in_session is None:
                raise HTTPException(409, "question is not assigned to this study session")
        now = _now(request)
        try:
            with conn.begin_nested():
                inserted = conn.execute(
                    text(
                        "insert into attempts (id, user_id, question_id, session_id, grade, "
                        "latency_ms, answered_at) "
                        "values (:id, :u, :q, :sid, :grade, :latency, :at) "
                        "on conflict (id) do nothing"
                    ),
                    {
                        "id": attempt_id,
                        "u": cfg.default_user_id,
                        "q": body.question_id,
                        "sid": body.session_id,
                        "grade": body.grade,
                        "latency": body.latency_ms,
                        "at": now,
                    },
                ).rowcount
        except IntegrityError as exc:
            raise HTTPException(409, "question already answered in this study session") from exc
        if not inserted:
            existing = conn.execute(
                text(
                    "select question_id, user_id, session_id, grade, latency_ms "
                    "from attempts where id = :id"
                ),
                {"id": attempt_id},
            ).one()
            if (
                existing.question_id != body.question_id
                or existing.user_id != cfg.default_user_id
                or existing.session_id != body.session_id
                or existing.grade != body.grade
                or existing.latency_ms != body.latency_ms
            ):
                raise HTTPException(409, "attempt_id already used for a different attempt")
            return JSONResponse(
                AttemptOut(attempt_id=attempt_id, duplicate=True).model_dump(mode="json"),
                status_code=200,
            )
        enqueue(
            conn,
            make_event(
                AttemptSubmitted(
                    attempt_id=attempt_id,
                    question_id=body.question_id,
                    concept_id=question.concept_id,
                    grade=body.grade,
                    session_id=body.session_id,
                    answered_at=now,
                ),
                user_id=cfg.default_user_id,
            ),
        )
        if body.session_id is not None:
            total_items = int(
                conn.execute(
                    text("select count(*) from study_session_items where session_id = :sid"),
                    {"sid": body.session_id},
                ).scalar_one()
            )
            remaining = int(
                conn.execute(
                    text(
                        "select count(*) from study_session_items si "
                        "where si.session_id = :sid "
                        "and not exists ("
                        "  select 1 from attempts a "
                        "  where a.user_id = :u and a.session_id = :sid "
                        "  and a.question_id = si.question_id"
                        ")"
                    ),
                    {"sid": body.session_id, "u": cfg.default_user_id},
                ).scalar_one()
            )
            if total_items > 0 and remaining == 0:
                conn.execute(
                    text(
                        "update study_sessions "
                        "set status = 'completed', started_at = coalesce(started_at, :now), "
                        "completed_at = :now, completed_by_attempt_id = :aid "
                        "where id = :sid and user_id = :u "
                        "and status in ('scheduled', 'in_progress')"
                    ),
                    {
                        "sid": body.session_id,
                        "u": cfg.default_user_id,
                        "now": now,
                        "aid": attempt_id,
                    },
                )
            else:
                conn.execute(
                    text(
                        "update study_sessions "
                        "set status = 'in_progress', started_at = coalesce(started_at, :now) "
                        "where id = :sid and user_id = :u and status = 'scheduled'"
                    ),
                    {"sid": body.session_id, "u": cfg.default_user_id, "now": now},
                )
    ATTEMPTS.labels("pass" if body.grade >= 3 else "fail").inc()
    return AttemptOut(attempt_id=attempt_id, duplicate=False)


@router.get("/mastery", response_model=list[MasteryOut])
def get_mastery(request: Request) -> list[MasteryOut]:
    with request.app.state.engine.connect() as conn:
        rows = concept_mastery(conn, _cfg(request).default_user_id, _now(request))
    return [
        MasteryOut(
            concept_id=r.concept_id,
            name=r.name,
            mastery=round(r.effective_mastery, 4),
            raw_mastery=round(r.raw_mastery, 4),
            attempts=r.attempt_count,
            correct=r.correct_count,
            last_attempt_at=r.last_attempt_at,
            status=r.status,
        )
        for r in rows
    ]


@router.get("/summary", response_model=SummaryOut)
def get_summary(request: Request) -> SummaryOut:
    cfg = _cfg(request)
    now = _now(request)
    with request.app.state.engine.connect() as conn:
        overdue, new = count_due(conn, cfg.default_user_id, now)
        concepts = concept_mastery(conn, cfg.default_user_id, now)
        today = conn.execute(
            text(
                "select count(*) from attempts where user_id = :u "
                "and answered_at >= date_trunc('day', cast(:now as timestamptz))"
            ),
            {"u": cfg.default_user_id, "now": now},
        ).scalar_one()
    seen = [c for c in concepts if c.status != "unseen"]
    average = sum(c.effective_mastery for c in seen) / len(seen) if seen else 0.0
    return SummaryOut(
        due=overdue,
        new_available=new,
        concepts_total=len(concepts),
        concepts_weak=sum(1 for c in concepts if c.status == "weak"),
        average_mastery=round(average, 4),
        attempts_today=int(today),
    )


@router.post("/internal/ticks/{name}")
def run_tick(name: str, body: TickIn, request: Request) -> dict[str, Any]:
    require_internal(request, request.headers.get("x-retenera-internal-token"))
    runner = TICKS.get(name)
    if runner is None:
        raise HTTPException(404, "unknown tick")
    cfg = _cfg(request)
    with request.app.state.engine.begin() as conn:
        inserted = conn.execute(
            text("insert into ticks (name, tick_key) values (:name, :key) on conflict do nothing"),
            {"name": name, "key": body.key},
        ).rowcount
        if not inserted:
            stored = conn.execute(
                text("select result from ticks where name = :name and tick_key = :key"),
                {"name": name, "key": body.key},
            ).scalar_one()
            TICK_COUNTER.labels(name, "duplicate").inc()
            return {"status": "duplicate", "name": name, "key": body.key, "result": stored}
        result = runner(conn, cfg, _now(request))
        conn.execute(
            text(
                "update ticks set result = cast(:result as jsonb) "
                "where name = :name and tick_key = :key"
            ),
            {"result": json.dumps(result, default=str), "name": name, "key": body.key},
        )
    TICK_COUNTER.labels(name, "executed").inc()
    log.info("tick_executed", name=name, key=body.key)
    return {"status": "executed", "name": name, "key": body.key, "result": result}


@router.get("/internal/reminders/pending", response_model=list[ReminderOut])
def pending_reminders(request: Request) -> list[ReminderOut]:
    require_internal(request, request.headers.get("x-retenera-internal-token"))
    with request.app.state.engine.connect() as conn:
        rows = conn.execute(
            text(
                "select id, user_id, kind, bucket_key, payload, created_at from reminders "
                "where delivered_at is null order by created_at limit 50"
            )
        ).all()
    out = []
    for r in rows:
        payload = r.payload or {}
        due = int(payload.get("due_count", 0))
        new = int(payload.get("new_count", 0))
        out.append(
            ReminderOut(
                id=r.id,
                user_id=r.user_id,
                kind=r.kind,
                bucket_key=r.bucket_key,
                text=(
                    f"Retenera: {due} review{'s' if due != 1 else ''} due, {new} new cards waiting."
                ),
                created_at=r.created_at,
            )
        )
    return out


@router.post("/internal/reminders/{reminder_id}/delivered")
def mark_delivered(reminder_id: UUID, request: Request) -> dict[str, bool]:
    require_internal(request, request.headers.get("x-retenera-internal-token"))
    with request.app.state.engine.begin() as conn:
        updated = conn.execute(
            text(
                "update reminders set delivered_at = now() where id = :id and delivered_at is null"
            ),
            {"id": reminder_id},
        ).rowcount
    return {"delivered": bool(updated)}


def utc_now() -> datetime:
    return datetime.now(UTC)
