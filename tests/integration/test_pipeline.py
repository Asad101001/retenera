from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import redis as redis_lib
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from retenera_analysis.handler import AnalysisHandler
from retenera_api.main import create_app
from retenera_core.blobstore import FilesystemBlobStore
from retenera_core.config import Settings
from retenera_core.events import DocumentEmbedded, make_event
from retenera_core.llm import LLMResponse
from retenera_core.streams import PhasedHandler, StreamConsumer
from retenera_ingest.handler import IngestHandler
from retenera_relay.relay import Relay


@pytest.fixture
def client(
    clean: None,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    blobstore: FilesystemBlobStore,
) -> Iterator[TestClient]:
    app = create_app(
        engine=engine,
        redis_client=redis_client,
        blobstore=blobstore,
        settings=Settings(max_upload_bytes=200_000),
    )
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def relay(engine: Engine, redis_client: "redis_lib.Redis[str]") -> Relay:
    return Relay(engine, redis_client)


@pytest.fixture
def worker(
    engine: Engine, redis_client: "redis_lib.Redis[str]", blobstore: FilesystemBlobStore
) -> StreamConsumer:
    handler = IngestHandler(blobstore)
    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=engine,
        stream="events.document",
        group="ingest",
        consumer="test-worker",
        handlers={"document.uploaded": handler.on_document_uploaded},
        claim_idle_ms=0,
    )
    consumer.ensure_group()
    return consumer


def _upload(client: TestClient, data: bytes, name: str = "lecture.pdf") -> Any:
    return client.post("/documents", files={"file": (name, data, "application/pdf")})


def _scalar(engine: Engine, sql: str) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql)).scalar()


def test_upload_is_extracted_end_to_end(
    client: TestClient,
    relay: Relay,
    worker: StreamConsumer,
    engine: Engine,
    blobstore: FilesystemBlobStore,
    lecture_pdf: bytes,
) -> None:
    response = _upload(client, lecture_pdf)
    assert response.status_code == 202
    doc_id = response.json()["id"]
    assert client.get(f"/documents/{doc_id}").json()["status"] == "UPLOADED"

    assert relay.publish_batch() == 1
    assert worker.run_once(block=False) == 1

    body = client.get(f"/documents/{doc_id}").json()
    assert body["status"] == "EXTRACTED"
    assert body["page_count"] == 3
    assert blobstore.exists(f"text/{doc_id}.txt")
    assert "transactional outbox" in blobstore.get(f"text/{doc_id}.txt").decode()
    outbox_sql = "select count(*) from outbox where event_type = 'document.extracted'"
    assert _scalar(engine, outbox_sql) == 1
    assert worker.pending_count() == 0

    docs = client.get("/documents").json()
    assert len(docs) == 1
    assert docs[0]["id"] == doc_id


def test_duplicate_upload_returns_same_document_and_one_event(
    client: TestClient, engine: Engine, lecture_pdf: bytes
) -> None:
    first = _upload(client, lecture_pdf)
    second = _upload(client, lecture_pdf, name="renamed.pdf")
    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert first.json()["id"] == second.json()["id"]
    assert _scalar(engine, "select count(*) from documents") == 1
    assert _scalar(engine, "select count(*) from outbox") == 1


def test_redelivered_event_has_no_second_effect(
    client: TestClient,
    relay: Relay,
    worker: StreamConsumer,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    lecture_pdf: bytes,
) -> None:
    _upload(client, lecture_pdf)
    relay.publish_batch()
    raw = redis_client.xrange("events.document")[0][1]["event"]
    worker.run_once(block=False)
    redis_client.xadd("events.document", {"event": raw})
    assert worker.run_once(block=False) == 1
    outbox_sql = "select count(*) from outbox where event_type = 'document.extracted'"
    assert _scalar(engine, outbox_sql) == 1
    assert _scalar(engine, "select count(*) from processed_events") == 1
    assert worker.pending_count() == 0


def test_crash_before_ack_is_recovered_by_reclaim(
    client: TestClient,
    relay: Relay,
    worker: StreamConsumer,
    engine: Engine,
    blobstore: FilesystemBlobStore,
    lecture_pdf: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc_id = _upload(client, lecture_pdf).json()["id"]
    relay.publish_batch()

    real_get = blobstore.get
    calls = {"n": 0}

    def flaky_get(key: str) -> bytes:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("blob store unreachable")
        return real_get(key)

    monkeypatch.setattr(blobstore, "get", flaky_get)

    worker.run_once(block=False)
    assert client.get(f"/documents/{doc_id}").json()["status"] == "UPLOADED"
    assert worker.pending_count() == 1
    assert _scalar(engine, "select count(*) from processed_events") == 0

    worker.run_once(block=False)
    assert client.get(f"/documents/{doc_id}").json()["status"] == "EXTRACTED"
    assert worker.pending_count() == 0
    outbox_sql = "select count(*) from outbox where event_type = 'document.extracted'"
    assert _scalar(engine, outbox_sql) == 1


def test_stale_stage_failure_cannot_regress_advanced_document(
    clean: None,
    client: TestClient,
    engine: Engine,
    lecture_pdf: bytes,
    blobstore: FilesystemBlobStore,
) -> None:
    doc_id = _upload(client, lecture_pdf).json()["id"]
    with engine.begin() as conn:
        conn.execute(
            text("update documents set status = 'CHUNKED' where id = :id"),
            {"id": doc_id},
        )

    handler = IngestHandler(blobstore)
    event = make_event(
        DocumentEmbedded(document_id=UUID(doc_id), chunk_count=1),
        user_id=UUID("00000000-0000-0000-0000-000000000001"),
    )
    with engine.begin() as conn:
        handler._fail(
            conn,
            event,
            UUID(doc_id),
            "late extraction error",
            stage="extract",
            expected_status="UPLOADED",
            expected_dlq_event_type="document.uploaded",
        )

    with engine.connect() as conn:
        status = conn.execute(
            text("select status from documents where id = :id"), {"id": doc_id}
        ).scalar_one()
        failures = conn.execute(
            text(
                "select count(*) from outbox where event_type = 'document.failed' "
                "and payload->>'document_id' = :id"
            ),
            {"id": doc_id},
        ).scalar_one()
    assert status == "CHUNKED"
    assert failures == 0


def test_unreadable_document_fails_permanently_and_is_acked(
    client: TestClient,
    relay: Relay,
    worker: StreamConsumer,
    engine: Engine,
    no_text_pdf: bytes,
) -> None:
    doc_id = _upload(client, no_text_pdf, name="scan.pdf").json()["id"]
    relay.publish_batch()
    worker.run_once(block=False)
    body = client.get(f"/documents/{doc_id}").json()
    assert body["status"] == "FAILED"
    assert "no extractable text" in body["error"]
    assert worker.pending_count() == 0
    assert _scalar(engine, "select count(*) from outbox where event_type = 'document.failed'") == 1


def test_non_pdf_and_oversize_uploads_are_rejected(client: TestClient) -> None:
    assert _upload(client, b"hello world").status_code == 415
    assert _upload(client, b"%PDF-" + b"0" * 300_000).status_code == 413


def test_unknown_document_is_404(client: TestClient) -> None:
    assert client.get("/documents/11111111-1111-1111-1111-111111111111").status_code == 404


def test_health_ready_and_minimal_ui(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok"}
    ready = client.get("/ready")
    assert ready.status_code == 200
    assert ready.json() == {
        "postgres": "ok",
        "outbox": "ok",
        "webhook_deliveries": "ok",
        "redis": "ok",
    }
    home = client.get("/")
    assert home.status_code == 200
    assert "Retenera" in home.text
    partial = client.get("/ui/documents")
    assert partial.status_code == 200
    assert "No documents uploaded yet." in partial.text


def test_ready_checks_blobstore_and_returns_503_on_failure(client: TestClient) -> None:
    class _StubMinioClient:
        def __init__(self, exists: bool) -> None:
            self.exists = exists

        def bucket_exists(self, bucket: str) -> bool:
            return self.exists

    class _StubMinioStore:
        def __init__(self, exists: bool) -> None:
            self.client = _StubMinioClient(exists)
            self.bucket = "retenera"

    assert isinstance(client.app, FastAPI)
    original = client.app.state.blobstore
    try:
        client.app.state.blobstore = _StubMinioStore(True)
        ok_resp = client.get("/ready")
        assert ok_resp.status_code == 200
        assert ok_resp.json() == {
            "postgres": "ok",
            "outbox": "ok",
            "webhook_deliveries": "ok",
            "redis": "ok",
            "blobstore": "ok",
        }

        client.app.state.blobstore = _StubMinioStore(False)
        fail_resp = client.get("/ready")
        assert fail_resp.status_code == 503
        assert fail_resp.json()["blobstore"] == "error: BucketNotFound"
    finally:
        client.app.state.blobstore = original


def test_correlation_id_flows_from_request_into_event(
    client: TestClient, engine: Engine, lecture_pdf: bytes
) -> None:
    response = client.post(
        "/documents",
        files={"file": ("l.pdf", lecture_pdf, "application/pdf")},
        headers={"x-correlation-id": "trace-me-123"},
    )
    assert response.headers["x-correlation-id"] == "trace-me-123"
    sql = "select payload->>'correlation_id' from outbox limit 1"
    assert _scalar(engine, sql) == "trace-me-123"


def test_text_blob_directory_is_isolated(blobstore: FilesystemBlobStore, tmp_path: Path) -> None:
    assert str(blobstore.root).startswith(str(tmp_path))


def test_full_phase2_pipeline_uploaded_to_embedded(
    client: TestClient,
    relay: Relay,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    blobstore: FilesystemBlobStore,
    lecture_pdf: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = IngestHandler(blobstore, redis=redis_client)
    monkeypatch.setattr(
        handler,
        "_call_embed",
        lambda texts: [[0.01 * (i + 1)] * 384 for i in range(len(texts))],
    )
    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=engine,
        stream="events.document",
        group="ingest-p2",
        consumer="test-worker-p2",
        handlers={
            "document.uploaded": handler.on_document_uploaded,
            "document.extracted": handler.on_document_extracted,
            "document.chunked": handler.on_document_chunked,
        },
        claim_idle_ms=0,
    )
    consumer.ensure_group()

    doc_id = _upload(client, lecture_pdf).json()["id"]

    # Step 1: UPLOADED -> EXTRACTED
    assert relay.publish_batch() == 1
    assert consumer.run_once(block=False) == 1
    assert client.get(f"/documents/{doc_id}").json()["status"] == "EXTRACTED"

    # Step 2: EXTRACTED -> CHUNKED
    assert relay.publish_batch() == 1
    assert consumer.run_once(block=False) == 1
    assert client.get(f"/documents/{doc_id}").json()["status"] == "CHUNKED"
    assert _scalar(engine, "select count(*) from chunks") >= 1

    # Step 3: CHUNKED -> EMBEDDED
    assert relay.publish_batch() == 1
    assert consumer.run_once(block=False) == 1
    assert client.get(f"/documents/{doc_id}").json()["status"] == "EMBEDDED"
    assert _scalar(engine, "select count(*) from chunks where embedding is not null") >= 1
    assert (
        _scalar(engine, "select count(*) from outbox where event_type = 'document.embedded'") == 1
    )


def test_analysis_llm_runs_outside_database_transaction_and_commits_once(
    clean: None,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import UUID, uuid4

    from retenera_analysis.extractor import canonical_concept_key

    user_id = UUID("00000000-0000-0000-0000-000000000001")
    document_id = uuid4()
    chunk_text = (
        "Selective Repeat retransmits only lost packets. Pipelining lets the sender transmit "
        "many segments before an ACK. SNMP runs over UDP."
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into documents "
                "(id, user_id, filename, content_type, content_hash, object_key, "
                "size_bytes, status) "
                "values (:id, :user_id, 'analysis.pdf', 'application/pdf', "
                ":hash, :key, 10, 'EMBEDDED')"
            ),
            {
                "id": document_id,
                "user_id": user_id,
                "hash": str(document_id),
                "key": f"raw/{document_id}",
            },
        )
        conn.execute(
            text(
                "insert into chunks (document_id, seq, text) values (:doc, 0, :body) returning id"
            ),
            {"doc": document_id, "body": chunk_text},
        ).scalar_one()

    event = make_event(DocumentEmbedded(document_id=document_id, chunk_count=1), user_id=user_id)
    raw = event.model_dump_json()
    redis_client.xadd("events.analysis-test", {"event": raw})
    generated: list[int] = []

    class _Gateway:
        providers = [object()]

        def generate(self, *args: Any, **kwargs: Any) -> LLMResponse:
            assert engine.pool.checkedout() == 0, "LLM inference must not hold a DB connection"
            generated.append(1)
            return LLMResponse(
                provider="test",
                model="test-model",
                content=(
                    '[{"name":"Pipelining","summary":"The sender transmits many '
                    'segments before an ACK.",'
                    '"question_prompt":"What does Pipelining let the sender do?",'
                    '"question_answer":"Transmit many segments before an ACK.","difficulty":2}]'
                ),
            )

    monkeypatch.setattr(
        "retenera_analysis.extractor._ml_entailment_score", lambda *_: 0.95
    )
    handler = AnalysisHandler(gateway=_Gateway())  # type: ignore[arg-type]
    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=engine,
        stream="events.analysis-test",
        group="analysis-phased-test",
        consumer="analysis-phased-test-worker",
        handlers={
            "document.embedded": PhasedHandler(
                prepare=handler.prepare_document_embedded,
                infer=handler.infer_document_embedded,
                commit=handler.commit_document_embedded,
            )
        },
        claim_idle_ms=0,
    )
    consumer.ensure_group()
    assert consumer.run_once(block=False) == 1
    assert consumer.pending_count() == 0

    with engine.connect() as conn:
        concepts = (
            conn.execute(text("select name from concepts where user_id = :u"), {"u": user_id})
            .scalars()
            .all()
        )
        questions = conn.execute(
            text("select count(*) from questions where user_id = :u"), {"u": user_id}
        ).scalar_one()
        processed = conn.execute(
            text("select count(*) from processed_events where consumer = 'analysis-phased-test'")
        ).scalar_one()
        knowledge_events = conn.execute(
            text("select count(*) from outbox where event_type = 'document.knowledge_extracted'")
        ).scalar_one()
    assert canonical_concept_key("Pipelining") in {canonical_concept_key(n) for n in concepts}
    assert questions == 1
    assert processed == 1
    assert knowledge_events == 1

    redis_client.xadd("events.analysis-test", {"event": raw})
    assert consumer.run_once(block=False) == 1
    assert len(generated) == 1, "duplicate event must not repeat LLM inference"
    assert consumer.pending_count() == 0


def test_malformed_llm_output_remains_pending_and_retries(
    clean: None,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import UUID, uuid4

    user_id = UUID("00000000-0000-0000-0000-000000000001")
    document_id = uuid4()
    chunk_text = (
        "Selective Repeat retransmits only lost packets. Pipelining lets the sender transmit "
        "many segments before an ACK."
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into documents "
                "(id, user_id, filename, content_type, content_hash, object_key, "
                "size_bytes, status) "
                "values (:id, :user_id, 'retry-analysis.pdf', 'application/pdf', "
                ":hash, :key, 10, 'EMBEDDED')"
            ),
            {
                "id": document_id,
                "user_id": user_id,
                "hash": str(document_id),
                "key": f"raw/{document_id}",
            },
        )
        conn.execute(
            text("insert into chunks (document_id, seq, text) values (:doc, 0, :body)"),
            {"doc": document_id, "body": chunk_text},
        )

    event = make_event(DocumentEmbedded(document_id=document_id, chunk_count=1), user_id=user_id)
    redis_client.xadd("events.analysis-malformed-test", {"event": event.model_dump_json()})

    class _Gateway:
        providers = [object()]

        def __init__(self) -> None:
            self.responses = [
                LLMResponse(provider="test", model="test-model", content="not valid JSON"),
                LLMResponse(
                    provider="test",
                    model="test-model",
                    content=(
                        '[{"name":"Pipelining","summary":"Sender transmits many segments.",'
                        '"question_prompt":"What does Pipelining let the sender do?",'
                        '"question_answer":"Transmit many segments before an ACK."}]'
                    ),
                ),
            ]

        def generate(self, *args: Any, **kwargs: Any) -> LLMResponse:
            return self.responses.pop(0)

    monkeypatch.setattr(
        "retenera_analysis.extractor._ml_entailment_score", lambda *_: 0.95
    )
    handler = AnalysisHandler(gateway=_Gateway())  # type: ignore[arg-type]
    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=engine,
        stream="events.analysis-malformed-test",
        group="analysis-malformed-test",
        consumer="analysis-malformed-test-worker",
        handlers={
            "document.embedded": PhasedHandler(
                prepare=handler.prepare_document_embedded,
                infer=handler.infer_document_embedded,
                commit=handler.commit_document_embedded,
            )
        },
        claim_idle_ms=0,
    )
    consumer.ensure_group()

    assert consumer.run_once(block=False) == 1
    assert consumer.pending_count() == 1
    with engine.connect() as conn:
        assert (
            conn.execute(
                text(
                    "select count(*) from processed_events "
                    "where consumer = 'analysis-malformed-test'"
                )
            ).scalar_one()
            == 0
        )

    assert consumer.run_once(block=False) == 1
    assert consumer.pending_count() == 0
    with engine.connect() as conn:
        assert (
            conn.execute(
                text(
                    "select count(*) from processed_events "
                    "where consumer = 'analysis-malformed-test'"
                )
            ).scalar_one()
            == 1
        )
        assert (
            conn.execute(
                text(
                    "select count(*) from questions q "
                    "join chunks c on c.id = q.chunk_id where c.document_id = :doc"
                ),
                {"doc": document_id},
            ).scalar_one()
            == 1
        )


def test_analysis_does_not_infer_edges_from_adjacent_concepts_or_generic_cues(
    clean: None, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uuid import UUID, uuid4

    user_id = UUID("00000000-0000-0000-0000-000000000001")
    document_id = uuid4()
    first_text = (
        "Transmission Control Protocol (TCP) provides reliable byte-stream delivery. "
        "TCP is widely used."
    )
    second_text = (
        "Sequence Numbers are used by TCP. TCP requires sequence numbers to order segments."
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into documents "
                "(id, user_id, filename, content_type, content_hash, object_key, "
                "size_bytes, status) "
                "values (:id, :user_id, 'edge-evidence.pdf', 'application/pdf', "
                ":hash, :key, 10, 'EMBEDDED')"
            ),
            {
                "id": document_id,
                "user_id": user_id,
                "hash": str(document_id),
                "key": f"raw/{document_id}",
            },
        )
        conn.execute(
            text("insert into chunks (document_id, seq, text) values (:doc, 0, :body)"),
            {"doc": document_id, "body": first_text},
        )
        conn.execute(
            text("insert into chunks (document_id, seq, text) values (:doc, 1, :body)"),
            {"doc": document_id, "body": second_text},
        )

    class _Gateway:
        providers = [object()]

        def generate(self, prompt: str, **kwargs: Any) -> LLMResponse:
            if "Sequence Numbers are used by TCP" in prompt:
                content = (
                    '[{"name":"Sequence Numbers","summary":"TCP requires sequence numbers '
                    'to order segments.","question_prompt":"How does TCP use sequence numbers?",'
                    '"question_answer":"TCP requires sequence numbers to order segments.",'
                    '"difficulty":3}]'
                )
            else:
                content = (
                    '[{"name":"TCP","summary":"TCP provides reliable byte-stream delivery.",'
                    '"question_prompt":"What delivery does TCP provide?",'
                    '"question_answer":"TCP provides reliable byte-stream delivery.",'
                    '"difficulty":3}]'
                )
            return LLMResponse(provider="test", model="test-model", content=content)

    monkeypatch.setattr(
        "retenera_analysis.extractor._ml_entailment_score", lambda *_: 0.95
    )
    handler = AnalysisHandler(gateway=_Gateway())  # type: ignore[arg-type]
    event = make_event(
        DocumentEmbedded(document_id=document_id, chunk_count=2),
        user_id=user_id,
    )
    with engine.connect() as conn:
        prepared = handler.prepare_document_embedded(conn, event)
    inferred = handler.infer_document_embedded(prepared)
    with engine.begin() as conn:
        handler.commit_document_embedded(conn, event, inferred)

    with engine.connect() as conn:
        edge_count = conn.execute(
            text("select count(*) from concept_edges where user_id = :u"),
            {"u": user_id},
        ).scalar_one()
    assert edge_count == 0
