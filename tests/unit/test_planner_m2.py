from datetime import UTC, datetime
from uuid import uuid4

from recall_api.agent import generate_candidates


class _FakeResult:
    def __init__(self, rows: list):
        self._rows = rows

    def all(self) -> list:
        return self._rows

    def __iter__(self):
        return iter(self._rows)


class _Row:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _FakeConn:
    def __init__(
        self, *, weights=None, weak=None, due=None, missing=None, rejected=None, open_keys=None
    ):
        self.weights = weights or []
        self.weak = weak or []
        self.due = due or []
        self.missing = missing or []
        self.rejected = rejected or []
        self.open_keys = open_keys or []

    def execute(self, stmt, params=None):
        sql = str(stmt).lower()
        if "from strategy_stats" in sql:
            return _FakeResult(self.weights)
        if "from concepts c left join learner_state" in sql:
            return _FakeResult(self.weak)
        if "from question_schedule s join questions" in sql:
            return _FakeResult(self.due)
        if "not exists" in sql and "from concepts c" in sql:
            return _FakeResult(self.missing)
        if "status = 'rejected'" in sql:
            return _FakeResult([_Row(candidate_key=k) for k in self.rejected])
        if "status in ('proposed', 'approved')" in sql:
            return _FakeResult([_Row(candidate_key=k) for k in self.open_keys])
        return _FakeResult([])


def test_weakest_concepts_prioritized_first() -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    c_weak = uuid4()
    c_mid = uuid4()
    conn = _FakeConn(
        weak=[
            _Row(id=c_weak, name="Selective Repeat", mastery=0.20, attempts=3),
            _Row(id=c_mid, name="Go-Back-N", mastery=0.55, attempts=2),
        ]
    )
    out = generate_candidates(conn, uuid4(), now, available_minutes=30)
    assert [c.payload["concept_name"] for c in out] == ["Selective Repeat", "Go-Back-N"]
    assert out[0].priority > out[1].priority
    assert "20%" in out[0].reason


def test_insufficient_available_time_skips_oversized_session() -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    cid = uuid4()
    # Hard concept (avg_diff=5.0 -> ~3.25 min/question), available_minutes=3 -> 0 questions fit
    conn = _FakeConn(
        due=[
            _Row(
                concept_id=cid,
                name="TCP Congestion Control",
                due_count=5,
                avg_diff=5.0,
                mastery=0.3,
            )
        ]
    )
    out = generate_candidates(conn, uuid4(), now, available_minutes=3)
    assert out == []


def test_rejected_recommendation_suppressed_during_cooldown() -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    cid = uuid4()
    conn = _FakeConn(
        weak=[_Row(id=cid, name="ACKed", mastery=0.30, attempts=2)],
        rejected=[f"review:{cid}"],
    )
    out = generate_candidates(conn, uuid4(), now, available_minutes=30)
    assert out == []


def test_poor_outcome_strategy_downweighted() -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    c1, c2 = uuid4(), uuid4()
    # review_concept had 0/8 improved outcomes -> lower weight than default 1.0
    conn = _FakeConn(
        weights=[_Row(strategy="review_concept", trials=8, successes=8, measured=8, improved=0)],
        weak=[_Row(id=c1, name="Packet", mastery=0.40, attempts=2)],
        missing=[_Row(id=c2, name="Flow Control")],
    )
    out = generate_candidates(conn, uuid4(), now, available_minutes=30)
    by_type = {c.action_type: c for c in out}
    # Without downweighting, review_concept at 0.40 mastery has priority 0.72; with 0/8 outcomes it drops below 0.65
    assert by_type["review_concept"].priority < 0.65


def test_review_and_new_material_balanced() -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    weak = [
        _Row(id=uuid4(), name=f"Weak-{i}", mastery=0.2 + i * 0.05, attempts=2) for i in range(4)
    ]
    missing = [_Row(id=uuid4(), name=f"New-{i}") for i in range(3)]
    conn = _FakeConn(weak=weak, missing=missing)
    out = generate_candidates(conn, uuid4(), now, available_minutes=60)
    types = [c.action_type for c in out[:3]]
    assert types == ["review_concept", "review_concept", "generate_quiz"]
