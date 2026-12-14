from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from retenera_core.learning import (
    PASS_GRADE,
    ScheduleState,
    effective_mastery,
    fold_mastery,
    fold_schedule,
    mastery_status,
)


@dataclass(frozen=True, slots=True)
class DueQuestion:
    question_id: UUID
    concept_id: UUID
    concept_name: str
    prompt: str
    answer: str
    difficulty: int
    due_at: datetime | None
    is_new: bool


@dataclass(frozen=True, slots=True)
class ConceptMastery:
    concept_id: UUID
    name: str
    raw_mastery: float
    effective_mastery: float
    attempt_count: int
    correct_count: int
    last_attempt_at: datetime | None
    status: str


def _lock(conn: Connection, key: str) -> None:
    conn.execute(text("select pg_advisory_xact_lock(hashtext(:key))"), {"key": key})


def rebuild_question(conn: Connection, user_id: UUID, question_id: UUID) -> ScheduleState | None:
    _lock(conn, f"question:{question_id}")
    rows = conn.execute(
        text(
            "select grade, answered_at from attempts "
            "where question_id = :q and user_id = :u order by answered_at, id"
        ),
        {"q": question_id, "u": user_id},
    ).all()
    if not rows:
        conn.execute(
            text("delete from question_schedule where question_id = :q"), {"q": question_id}
        )
        return None
    state = fold_schedule((int(r.grade), r.answered_at) for r in rows)
    conn.execute(
        text(
            "insert into question_schedule (question_id, user_id, ease, interval_days, "
            "repetitions, lapses, last_grade, last_answered_at, due_at, updated_at) "
            "values (:q, :u, :ease, :interval, :reps, :lapses, :grade, :answered, :due, now()) "
            "on conflict (question_id) do update set ease = excluded.ease, "
            "interval_days = excluded.interval_days, repetitions = excluded.repetitions, "
            "lapses = excluded.lapses, last_grade = excluded.last_grade, "
            "last_answered_at = excluded.last_answered_at, due_at = excluded.due_at, "
            "updated_at = now()"
        ),
        {
            "q": question_id,
            "u": user_id,
            "ease": state.ease,
            "interval": state.interval_days,
            "reps": state.repetitions,
            "lapses": state.lapses,
            "grade": state.last_grade,
            "answered": state.last_answered_at,
            "due": state.due_at,
        },
    )
    return state


def rebuild_concept(conn: Connection, user_id: UUID, concept_id: UUID) -> float:
    _lock(conn, f"concept:{concept_id}")
    rows = conn.execute(
        text(
            "select a.grade, a.answered_at from attempts a "
            "join questions q on q.id = a.question_id "
            "where q.concept_id = :c and a.user_id = :u order by a.answered_at, a.id"
        ),
        {"c": concept_id, "u": user_id},
    ).all()
    if not rows:
        conn.execute(
            text("delete from learner_state where user_id = :u and concept_id = :c"),
            {"u": user_id, "c": concept_id},
        )
        return 0.0
    grades = [int(r.grade) for r in rows]
    mastery = fold_mastery(grades)
    conn.execute(
        text(
            "insert into learner_state (user_id, concept_id, mastery, attempt_count, "
            "correct_count, last_attempt_at, updated_at) "
            "values (:u, :c, :m, :n, :ok, :last, now()) "
            "on conflict (user_id, concept_id) do update set mastery = excluded.mastery, "
            "attempt_count = excluded.attempt_count, correct_count = excluded.correct_count, "
            "last_attempt_at = excluded.last_attempt_at, updated_at = now()"
        ),
        {
            "u": user_id,
            "c": concept_id,
            "m": mastery,
            "n": len(grades),
            "ok": sum(1 for g in grades if g >= PASS_GRADE),
            "last": rows[-1].answered_at,
        },
    )
    return mastery


def rebuild_user(conn: Connection, user_id: UUID) -> dict[str, int]:
    questions = conn.execute(
        text("select distinct question_id from attempts where user_id = :u"), {"u": user_id}
    ).all()
    concepts = conn.execute(
        text(
            "select distinct q.concept_id from attempts a join questions q on q.id = a.question_id "
            "where a.user_id = :u"
        ),
        {"u": user_id},
    ).all()
    for row in questions:
        rebuild_question(conn, user_id, row.question_id)
    for row in concepts:
        rebuild_concept(conn, user_id, row.concept_id)
    return {"questions": len(questions), "concepts": len(concepts)}


def _due_row(r: Any, is_new: bool) -> DueQuestion:
    return DueQuestion(
        question_id=r.id,
        concept_id=r.concept_id,
        concept_name=r.name,
        prompt=r.prompt,
        answer=r.answer,
        difficulty=r.difficulty,
        due_at=r.due_at,
        is_new=is_new,
    )


def due_questions(
    conn: Connection, user_id: UUID, now: datetime, limit: int, max_new: int
) -> list[DueQuestion]:
    overdue = conn.execute(
        text(
            "select q.id, q.concept_id, c.name, q.prompt, q.answer, q.difficulty, s.due_at "
            "from question_schedule s join questions q on q.id = s.question_id "
            "join concepts c on c.id = q.concept_id "
            "where s.user_id = :u and s.due_at <= :now and q.grounded is true "
            "order by s.due_at, q.id limit :limit"
        ),
        {"u": user_id, "now": now, "limit": limit},
    ).all()
    result = [_due_row(r, False) for r in overdue]
    remaining = min(limit - len(result), max_new)
    if remaining > 0:
        fresh = conn.execute(
            text(
                "select q.id, q.concept_id, c.name, q.prompt, q.answer, q.difficulty, "
                "null::timestamptz as due_at "
                "from questions q join concepts c on c.id = q.concept_id "
                "where q.user_id = :u and q.grounded is true and not exists "
                "(select 1 from question_schedule s where s.question_id = q.id) "
                "order by q.created_at, q.id limit :limit"
            ),
            {"u": user_id, "limit": remaining},
        ).all()
        result.extend(_due_row(r, True) for r in fresh)
    return result


def count_due(conn: Connection, user_id: UUID, now: datetime) -> tuple[int, int]:
    overdue = conn.execute(
        text(
            "select count(*) from question_schedule s "
            "join questions q on q.id = s.question_id "
            "where s.user_id = :u and s.due_at <= :now and q.grounded is true"
        ),
        {"u": user_id, "now": now},
    ).scalar_one()
    new = conn.execute(
        text(
            "select count(*) from questions q "
            "where q.user_id = :u and q.grounded is true and not exists "
            "(select 1 from question_schedule s where s.question_id = q.id)"
        ),
        {"u": user_id},
    ).scalar_one()
    return int(overdue), int(new)


def concept_mastery(conn: Connection, user_id: UUID, now: datetime) -> list[ConceptMastery]:
    rows = conn.execute(
        text(
            "select c.id, c.name, coalesce(ls.mastery, 0) as mastery, "
            "coalesce(ls.attempt_count, 0) as attempt_count, "
            "coalesce(ls.correct_count, 0) as correct_count, ls.last_attempt_at, "
            "coalesce((select avg(s.interval_days) from question_schedule s "
            "join questions q on q.id = s.question_id where q.concept_id = c.id), 0) as stability "
            "from concepts c left join learner_state ls "
            "on ls.concept_id = c.id and ls.user_id = c.user_id where c.user_id = :u"
        ),
        {"u": user_id},
    ).all()
    result = []
    for r in rows:
        effective = effective_mastery(float(r.mastery), r.last_attempt_at, float(r.stability), now)
        result.append(
            ConceptMastery(
                concept_id=r.id,
                name=r.name,
                raw_mastery=float(r.mastery),
                effective_mastery=effective,
                attempt_count=int(r.attempt_count),
                correct_count=int(r.correct_count),
                last_attempt_at=r.last_attempt_at,
                status=mastery_status(int(r.attempt_count), effective),
            )
        )
    result.sort(key=lambda c: (c.status == "unseen", c.effective_mastery, c.name))
    return result
