import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import redis as redis_lib
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import OperationalError

from retenera_core.blobstore import FilesystemBlobStore
from retenera_core.config import get_settings

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://retenera:retenera@localhost:5432/retenera_test"
)
REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15")
REQUIRE_INTEGRATION = os.environ.get("REQUIRE_INTEGRATION") == "1"


def _unavailable(reason: str) -> None:
    if REQUIRE_INTEGRATION:
        pytest.fail(reason)
    pytest.skip(reason)


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    os.environ["DATABASE_URL"] = DB_URL
    get_settings.cache_clear()
    eng = create_engine(DB_URL)
    try:
        with eng.connect() as conn:
            conn.execute(text("select 1"))
    except OperationalError:
        _unavailable("postgres not available")
    cfg = Config(str(ROOT / "db" / "alembic.ini"))
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    yield eng
    eng.dispose()


@pytest.fixture(scope="session")
def redis_client() -> "Iterator[redis_lib.Redis[str]]":
    client: redis_lib.Redis[str] = redis_lib.Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        client.ping()
    except redis_lib.exceptions.ConnectionError:
        _unavailable("redis not available")
    yield client
    client.close()


@pytest.fixture
def clean(engine: Engine, redis_client: "redis_lib.Redis[str]") -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "truncate documents, chunks, concepts, concept_edges, questions, "
                "attempts, learner_state, question_schedule, ticks, reminders, "
                "study_session_items, study_sessions, material_requests, intervention_outcomes, "
                "agent_runs, proposed_actions, agent_steps, agent_jobs, audit_log, "
                "strategy_stats, outbox, processed_events restart identity cascade"
            )
        )
    redis_client.flushdb()


@pytest.fixture
def blobstore(tmp_path: Path) -> FilesystemBlobStore:
    store = FilesystemBlobStore(tmp_path / "blobs")
    store.ensure()
    return store


@pytest.fixture
def lecture_pdf() -> bytes:
    return (FIXTURES / "lecture_sample.pdf").read_bytes()


@pytest.fixture
def no_text_pdf() -> bytes:
    return (FIXTURES / "no_text.pdf").read_bytes()
