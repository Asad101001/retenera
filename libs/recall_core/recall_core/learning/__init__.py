from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

PASS_GRADE = 3
MIN_EASE = 1.3
DEFAULT_EASE = 2.5
MASTERY_ALPHA_FLOOR = 0.3
STRONG_MASTERY = 0.75
WEAK_MASTERY = 0.4


@dataclass(frozen=True, slots=True)
class ScheduleState:
    ease: float = DEFAULT_EASE
    interval_days: int = 0
    repetitions: int = 0
    lapses: int = 0
    last_grade: int | None = None
    last_answered_at: datetime | None = None
    due_at: datetime | None = None


def apply_sm2(state: ScheduleState, grade: int, answered_at: datetime) -> ScheduleState:
    if not 0 <= grade <= 5:
        raise ValueError(f"grade must be between 0 and 5, got {grade}")
    if grade < PASS_GRADE:
        return replace(
            state,
            repetitions=0,
            interval_days=1,
            lapses=state.lapses + 1,
            last_grade=grade,
            last_answered_at=answered_at,
            due_at=answered_at + timedelta(days=1),
        )
    miss = 5 - grade
    ease = max(MIN_EASE, state.ease + 0.1 - miss * (0.08 + miss * 0.02))
    repetitions = state.repetitions + 1
    if repetitions == 1:
        interval = 1
    elif repetitions == 2:
        interval = 6
    else:
        interval = max(state.interval_days + 1, round(state.interval_days * ease))
    return replace(
        state,
        ease=ease,
        repetitions=repetitions,
        interval_days=interval,
        last_grade=grade,
        last_answered_at=answered_at,
        due_at=answered_at + timedelta(days=interval),
    )


def fold_schedule(attempts: Iterable[tuple[int, datetime]]) -> ScheduleState:
    state = ScheduleState()
    for grade, answered_at in attempts:
        state = apply_sm2(state, grade, answered_at)
    return state


def fold_mastery(grades: Iterable[int]) -> float:
    mastery = 0.0
    for index, grade in enumerate(grades):
        alpha = max(MASTERY_ALPHA_FLOOR, 1.0 / (index + 1))
        mastery += alpha * (grade / 5.0 - mastery)
    return min(1.0, max(0.0, mastery))


def effective_mastery(
    mastery: float,
    last_attempt_at: datetime | None,
    stability_days: float,
    now: datetime,
) -> float:
    if last_attempt_at is None:
        return 0.0
    elapsed_days = max(0.0, (now - last_attempt_at).total_seconds() / 86400.0)
    half_life = max(1.0, stability_days)
    decay = float(0.5 ** (elapsed_days / half_life))
    return min(1.0, max(0.0, mastery * decay))


def mastery_status(attempt_count: int, effective: float) -> str:
    if attempt_count == 0:
        return "unseen"
    if effective >= STRONG_MASTERY:
        return "strong"
    if effective < WEAK_MASTERY:
        return "weak"
    return "learning"
