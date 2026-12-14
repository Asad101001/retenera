from uuid import UUID

import httpx
import pytest
import redis as redis_lib
from sqlalchemy import Connection, Engine, text

import retenera_ingest.handler as ingest_handler
from retenera_core.blobstore import FilesystemBlobStore
from retenera_core.dlq import replay_dlq, send_to_dlq
from retenera_core.events import (
    DocumentChunked,
    DocumentExtracted,
    DocumentUploaded,
    Event,
    make_event,
)
from retenera_core.outbox import enqueue
from retenera_core.streams import DeadLetter, StreamConsumer
from retenera_ingest.handler import IngestHandler
from retenera_relay.relay import Relay

USER = UUID("00000000-0000-0000-0000-000000000001")


def _scalar(engine: Engine, sql: str, **params: object) -> object:
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar()


def _chunked_document(engine: Engine) -> UUID:
    with engine.begin() as conn:
        doc_id = conn.execute(
            text(
                "insert into documents (user_id, filename, content_type, content_hash, "
                "object_key, size_bytes, status) values (:u, 'x.pdf', 'application/pdf', 'h', "
                "'k', 1, 'CHUNKED') returning id"
            ),
            {"u": USER},
        ).scalar_one()
        conn.execute(
            text("insert into chunks (document_id, seq, text) values (:d, 0, 'hello world')"),
            {"d": doc_id},
        )
        enqueue(
            conn,
            make_event(
                DocumentChunked(document_id=doc_id, chunk_count=1, text_key="t"), user_id=USER
            ),
        )
    return UUID(str(doc_id))


def test_stale_embedding_commit_cannot_overwrite_completed_document(
    clean: None,
    engine: Engine,
    blobstore: FilesystemBlobStore,
) -> None:
    doc_id = _chunked_document(engine)
    with engine.begin() as conn:
        chunk_id = conn.execute(
            text("select id from chunks where document_id = :d"), {"d": doc_id}
        ).scalar_one()
        conn.execute(
            text("update chunks set embedding = cast(:vec as vector) where id = :id"),
            {"vec": "[" + ",".join(["0.1"] * 384) + "]", "id": chunk_id},
        )
        conn.execute(
            text("update documents set status = 'EMBEDDED' where id = :id"),
            {"id": doc_id},
        )

    event = make_event(
        DocumentChunked(document_id=doc_id, chunk_count=1, text_key="t"), user_id=USER
    )
    handler = IngestHandler(blobstore)
    inferred = (
        DocumentChunked.model_validate(event.payload),
        [(chunk_id, "hello world")],
        [[0.9] * 384],
    )
    with engine.begin() as conn:
        handler.commit_chunked(conn, event, inferred)

    embedding = str(
        _scalar(
            engine,
            "select embedding::text from chunks where id = :id",
            id=chunk_id,
        )
    )
    assert embedding.startswith("[0.1,0.1")
    assert (
        _scalar(
            engine,
            "select count(*) from outbox where event_type = 'document.embedded'",
        )
        == 0
    )


def test_uploaded_event_dead_letter_can_be_replayed_at_its_original_stage(
    clean: None,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    blobstore: FilesystemBlobStore,
    lecture_pdf: bytes,
) -> None:
    object_key = "raw/replay-upload.pdf"
    blobstore.put(object_key, lecture_pdf, "application/pdf")
    with engine.begin() as conn:
        doc_id = conn.execute(
            text(
                "insert into documents (user_id, filename, content_type, content_hash, "
                "object_key, size_bytes, status) values (:u, 'replay.pdf', "
                "'application/pdf', 'replay-upload-hash', :key, :size, 'UPLOADED') "
                "returning id"
            ),
            {"u": USER, "key": object_key, "size": len(lecture_pdf)},
        ).scalar_one()

    event = make_event(
        DocumentUploaded(
            document_id=doc_id,
            object_key=object_key,
            filename="replay.pdf",
            content_hash="replay-upload-hash",
        ),
        user_id=USER,
    )
    handler = IngestHandler(blobstore)

    with engine.begin() as conn:
        handler.on_dead_letter(conn, event, "temporary upload-stage failure")
    assert _scalar(engine, "select status from documents where id = :d", d=doc_id) == "DLQ"
    assert (
        _scalar(engine, "select dlq_event_type from documents where id = :d", d=doc_id)
        == "document.uploaded"
    )

    send_to_dlq(
        redis_client,
        "events.document",
        {"event": event.model_dump_json()},
        "temporary upload-stage failure",
        3,
        source_message_id="upload-replay-source",
    )
    assert replay_dlq(redis_client, "events.document") == 1
    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=engine,
        stream="events.document",
        group="ingest-upload-replay",
        consumer="upload-replay-worker",
        handlers={"document.uploaded": handler.on_document_uploaded},
        on_dead_letter=handler.on_dead_letter,
        claim_idle_ms=0,
    )
    consumer.ensure_group()
    assert consumer.run_once(block=False) == 1
    assert consumer.pending_count() == 0

    assert _scalar(engine, "select status from documents where id = :d", d=doc_id) == "EXTRACTED"
    assert _scalar(engine, "select dlq_event_type from documents where id = :d", d=doc_id) is None
    assert (
        _scalar(
            engine,
            "select count(*) from outbox where event_type = 'document.extracted' "
            "and payload->'payload'->>'document_id' = :id",
            id=str(doc_id),
        )
        == 1
    )


def test_extracted_event_dead_letter_can_be_replayed_at_its_original_stage(
    clean: None,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    blobstore: FilesystemBlobStore,
) -> None:
    text_key = "text/replay-extracted.txt"
    body = "TCP provides reliable byte-stream delivery.\n\nUDP is connectionless."
    blobstore.put(text_key, body.encode("utf-8"), "text/plain")
    with engine.begin() as conn:
        doc_id = conn.execute(
            text(
                "insert into documents (user_id, filename, content_type, content_hash, "
                "object_key, size_bytes, status, text_key) values (:u, 'replay.pdf', "
                "'application/pdf', 'replay-extracted-hash', 'raw/replay-extracted.pdf', "
                "1, 'EXTRACTED', :text_key) returning id"
            ),
            {"u": USER, "text_key": text_key},
        ).scalar_one()

    event = make_event(
        DocumentExtracted(
            document_id=doc_id,
            page_count=1,
            char_count=len(body),
            text_key=text_key,
        ),
        user_id=USER,
    )
    handler = IngestHandler(blobstore)

    with engine.begin() as conn:
        handler.on_dead_letter(conn, event, "temporary extraction-stage failure")
    assert _scalar(engine, "select status from documents where id = :d", d=doc_id) == "DLQ"
    assert (
        _scalar(engine, "select dlq_event_type from documents where id = :d", d=doc_id)
        == "document.extracted"
    )

    send_to_dlq(
        redis_client,
        "events.document",
        {"event": event.model_dump_json()},
        "temporary extraction-stage failure",
        3,
        source_message_id="extracted-replay-source",
    )
    assert replay_dlq(redis_client, "events.document") == 1
    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=engine,
        stream="events.document",
        group="ingest-extracted-replay",
        consumer="extracted-replay-worker",
        handlers={"document.extracted": handler.on_document_extracted},
        on_dead_letter=handler.on_dead_letter,
        claim_idle_ms=0,
    )
    consumer.ensure_group()
    assert consumer.run_once(block=False) == 1
    assert consumer.pending_count() == 0

    assert _scalar(engine, "select status from documents where id = :d", d=doc_id) == "CHUNKED"
    assert _scalar(engine, "select dlq_event_type from documents where id = :d", d=doc_id) is None
    assert _scalar(engine, "select count(*) from chunks where document_id = :d", d=doc_id) >= 1
    assert (
        _scalar(
            engine,
            "select count(*) from outbox where event_type = 'document.chunked' "
            "and payload->'payload'->>'document_id' = :id",
            id=str(doc_id),
        )
        == 1
    )


def test_stale_dead_letter_cannot_regress_a_later_document_stage(
    clean: None,
    engine: Engine,
    blobstore: FilesystemBlobStore,
) -> None:
    doc_id = _chunked_document(engine)
    stale_event = Event(
        type="document.uploaded",
        correlation_id="stale-upload-event",
        user_id=USER,
        payload={"document_id": str(doc_id)},
    )
    handler = IngestHandler(blobstore)

    with engine.begin() as conn:
        handler.on_dead_letter(conn, stale_event, "late upload-stage failure")

    assert _scalar(engine, "select status from documents where id = :d", d=doc_id) == "CHUNKED"
    assert _scalar(engine, "select dlq_event_type from documents where id = :d", d=doc_id) is None
    assert _scalar(engine, "select error from documents where id = :d", d=doc_id) is None


def test_dead_lettered_event_can_be_replayed_and_then_succeeds(
    clean: None,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    blobstore: FilesystemBlobStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ingest_handler, "_ML_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(ingest_handler, "_ML_BASE_DELAY", 0.0)
    handler = ingest_handler.IngestHandler(blobstore)
    state = {"ml_up": False}

    def embed(texts: list[str]) -> list[list[float]]:
        if not state["ml_up"]:
            raise httpx.ConnectError("ml down")
        return [[0.0] * 384 for _ in texts]

    monkeypatch.setattr(handler, "_call_embed", embed)
    doc_id = _chunked_document(engine)
    Relay(engine, redis_client).publish_batch()
    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=engine,
        stream="events.document",
        group="ingest",
        consumer="c1",
        handlers={"document.chunked": handler.on_document_chunked},
        on_dead_letter=handler.on_dead_letter,
        claim_idle_ms=0,
    )
    consumer.ensure_group()

    consumer.run_once(block=False)

    assert redis_client.xlen("dlq.events.document") == 1
    assert consumer.pending_count() == 0
    assert _scalar(engine, "select count(*) from processed_events") == 0
    status = _scalar(engine, "select status from documents where id = :d", d=doc_id)
    error = str(_scalar(engine, "select error from documents where id = :d", d=doc_id))
    assert status == "DLQ"
    assert (
        _scalar(engine, "select dlq_event_type from documents where id = :d", d=doc_id)
        == "document.chunked"
    )
    assert error.startswith("dead-lettered:")

    state["ml_up"] = True
    assert replay_dlq(redis_client, "events.document") == 1
    consumer.run_once(block=False)

    assert _scalar(engine, "select status from documents where id = :d", d=doc_id) == "EMBEDDED"
    assert _scalar(engine, "select dlq_event_type from documents where id = :d", d=doc_id) is None
    assert redis_client.xlen("dlq.events.document") == 0
    assert consumer.pending_count() == 0


def test_poison_message_is_dead_lettered_after_max_deliveries(
    clean: None, engine: Engine, redis_client: "redis_lib.Redis[str]"
) -> None:
    calls = {"n": 0}

    def always_fails(conn: Connection, event: Event) -> None:
        calls["n"] += 1
        raise RuntimeError("boom")

    _chunked_document(engine)
    Relay(engine, redis_client).publish_batch()
    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=engine,
        stream="events.document",
        group="ingest",
        consumer="c1",
        handlers={"document.chunked": always_fails},
        max_deliveries=3,
        claim_idle_ms=0,
    )
    consumer.ensure_group()
    for _ in range(8):
        consumer.run_once(block=False)

    assert calls["n"] == 3
    assert redis_client.xlen("dlq.events.document") == 1
    assert consumer.pending_count() == 0
    entry = redis_client.xrange("dlq.events.document")[0][1]
    assert "max deliveries exceeded" in entry["dlq_error"]
    assert "event" in entry


def test_dead_letter_hook_failure_keeps_message_pending_and_retries(
    clean: None, engine: Engine, redis_client: "redis_lib.Redis[str]"
) -> None:
    _chunked_document(engine)
    Relay(engine, redis_client).publish_batch()
    hook_calls = {"n": 0}

    def fail_once(conn: Connection, event: Event, error: str) -> None:
        hook_calls["n"] += 1
        if hook_calls["n"] == 1:
            raise RuntimeError("database unavailable")

    def dead_letter_handler(conn: Connection, event: Event) -> None:
        raise DeadLetter("permanent processing failure", attempts=2)

    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=engine,
        stream="events.document",
        group="ingest",
        consumer="c1",
        handlers={"document.chunked": dead_letter_handler},
        on_dead_letter=fail_once,
        claim_idle_ms=0,
    )
    consumer.ensure_group()

    consumer.run_once(block=False)

    assert consumer.pending_count() == 1
    assert redis_client.xlen("dlq.events.document") == 0
    assert hook_calls["n"] == 1

    consumer.run_once(block=False)

    assert consumer.pending_count() == 0
    assert redis_client.xlen("dlq.events.document") == 1
    assert hook_calls["n"] == 2


@pytest.mark.parametrize(
    "fields",
    [
        {"unexpected": "payload"},
        {"event": "{not-json"},
    ],
)
def test_malformed_messages_are_dead_lettered_before_ack(
    clean: None,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    fields: dict[str, str],
) -> None:
    redis_client.xadd("events.document", fields)
    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=engine,
        stream="events.document",
        group="ingest",
        consumer="c1",
        handlers={},
        claim_idle_ms=0,
    )
    consumer.ensure_group()

    consumer.run_once(block=False)

    assert consumer.pending_count() == 0
    assert redis_client.xlen("dlq.events.document") == 1
    entry = redis_client.xrange("dlq.events.document")[0][1]
    assert entry.get("dlq_source_id")
    assert entry.get("dlq_error", "").startswith("malformed")


def test_dlq_write_is_idempotent_and_replay_clears_source_mapping(
    clean: None, redis_client: "redis_lib.Redis[str]"
) -> None:
    message = {"event": '{"id":"event-1"}'}
    send_to_dlq(
        redis_client,
        "events.document",
        message,
        "handler failed",
        3,
        source_message_id="1710000000000-0",
    )
    send_to_dlq(
        redis_client,
        "events.document",
        message,
        "handler failed again",
        4,
        source_message_id="1710000000000-0",
    )

    assert redis_client.xlen("dlq.events.document") == 1
    assert redis_client.hlen("dlq.events.document:source_ids") == 1
    assert replay_dlq(redis_client, "events.document") == 1
    assert redis_client.xlen("events.document") == 1
    assert redis_client.hlen("dlq.events.document:source_ids") == 0


def test_dlq_replay_moves_entry_and_clears_mapping_atomically(
    clean: None, redis_client: "redis_lib.Redis[str]"
) -> None:
    redis_client.xadd(
        "dlq.events.document",
        {
            "event": '{"id":"atomic-replay"}',
            "dlq_error": "temporary outage",
            "dlq_attempts": "3",
            "dlq_source_id": "1710000000000-1",
        },
    )
    redis_client.hset("dlq.events.document:source_ids", "1710000000000-1", "1710000000001-0")

    assert replay_dlq(redis_client, "events.document") == 1
    assert redis_client.xlen("dlq.events.document") == 0
    assert redis_client.xlen("events.document") == 1
    assert redis_client.hlen("dlq.events.document:source_ids") == 0
    replayed = redis_client.xrange("events.document")[0][1]
    assert replayed == {"event": '{"id":"atomic-replay"}'}
