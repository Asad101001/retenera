import random
from datetime import UTC, datetime, timedelta

import pytest

from retenera_core.learning import (
    MIN_EASE,
    ScheduleState,
    apply_sm2,
    effective_mastery,
    fold_mastery,
    fold_schedule,
    mastery_status,
)

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def test_first_passes_follow_sm2_intervals() -> None:
    first = apply_sm2(ScheduleState(), 4, T0)
    second = apply_sm2(first, 4, T0 + timedelta(days=1))
    third = apply_sm2(second, 4, T0 + timedelta(days=7))
    assert (first.interval_days, second.interval_days) == (1, 6)
    assert third.interval_days > second.interval_days
    assert third.due_at == T0 + timedelta(days=7 + third.interval_days)


def test_lapse_resets_repetitions_and_keeps_ease() -> None:
    learned = fold_schedule([(5, T0), (5, T0 + timedelta(days=1)), (5, T0 + timedelta(days=7))])
    lapsed = apply_sm2(learned, 1, T0 + timedelta(days=20))
    assert lapsed.repetitions == 0
    assert lapsed.interval_days == 1
    assert lapsed.lapses == 1
    assert lapsed.ease == learned.ease


def test_ease_never_drops_below_floor() -> None:
    state = ScheduleState()
    for i in range(30):
        state = apply_sm2(state, 3, T0 + timedelta(days=i))
    assert state.ease == pytest.approx(MIN_EASE)


def test_perfect_answers_raise_ease() -> None:
    assert apply_sm2(ScheduleState(), 5, T0).ease > ScheduleState().ease


def test_invalid_grade_is_rejected() -> None:
    with pytest.raises(ValueError):
        apply_sm2(ScheduleState(), 6, T0)
    with pytest.raises(ValueError):
        apply_sm2(ScheduleState(), -1, T0)


def test_interval_always_grows_on_consecutive_passes() -> None:
    state = ScheduleState()
    previous = 0
    for i in range(12):
        state = apply_sm2(state, 3, T0 + timedelta(days=i))
        assert state.interval_days >= previous
        previous = state.interval_days


def test_mastery_first_attempt_equals_grade_fraction() -> None:
    assert fold_mastery([5]) == pytest.approx(1.0)
    assert fold_mastery([2]) == pytest.approx(0.4)


def test_mastery_moves_toward_recent_results() -> None:
    improving = fold_mastery([0, 0, 0, 5, 5, 5, 5])
    declining = fold_mastery([5, 5, 5, 0, 0, 0, 0])
    assert improving > declining
    assert 0.0 <= declining <= improving <= 1.0


def test_mastery_stays_within_bounds() -> None:
    rng = random.Random(7)
    for _ in range(50):
        grades = [rng.randint(0, 5) for _ in range(rng.randint(1, 40))]
        assert 0.0 <= fold_mastery(grades) <= 1.0


def test_effective_mastery_decays_with_time_and_slower_with_stability() -> None:
    fresh = effective_mastery(0.8, T0, 5, T0)
    later = effective_mastery(0.8, T0, 5, T0 + timedelta(days=5))
    stable = effective_mastery(0.8, T0, 30, T0 + timedelta(days=5))
    assert fresh == pytest.approx(0.8)
    assert later == pytest.approx(0.4)
    assert stable > later


def test_effective_mastery_of_unseen_concept_is_zero() -> None:
    assert effective_mastery(0.9, None, 10, T0) == 0.0


def test_status_labels() -> None:
    assert mastery_status(0, 0.0) == "unseen"
    assert mastery_status(3, 0.9) == "strong"
    assert mastery_status(3, 0.5) == "learning"
    assert mastery_status(3, 0.2) == "weak"


def test_fold_is_deterministic_for_same_ordered_input() -> None:
    attempts = [(4, T0), (2, T0 + timedelta(days=1)), (5, T0 + timedelta(days=2))]
    assert fold_schedule(attempts) == fold_schedule(list(attempts))
