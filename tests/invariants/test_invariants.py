import redis as redis_lib
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from retenera_api.main import create_app
from retenera_core.blobstore import FilesystemBlobStore
from retenera_core.streams import StreamConsumer
from retenera_ingest.handler import IngestHandler
from retenera_relay.relay import Relay


def _drain(
    engine: Engine, redis_client: "redis_lib.Redis[str]", store: FilesystemBlobStore
) -> None:
    relay = Relay(engine, redis_client)
    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=engine,
        stream="events.document",
        group="ingest",
        consumer="inv-worker",
        handlers={"document.uploaded": IngestHandler(store).on_document_uploaded},
        claim_idle_ms=0,
    )
    consumer.ensure_group()
    for _ in range(5):
        relay.publish_batch()
        consumer.run_once(block=False)


def test_pipeline_invariants_hold_after_mixed_workload(
    clean: None,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    blobstore: FilesystemBlobStore,
    lecture_pdf: bytes,
    no_text_pdf: bytes,
) -> None:
    app = create_app(engine=engine, redis_client=redis_client, blobstore=blobstore)
    with TestClient(app) as client:
        for i in range(4):
            payload = lecture_pdf + f"\n% variant {i}\n".encode()
            client.post("/documents", files={"file": (f"d{i}.pdf", payload, "application/pdf")})
        client.post("/documents", files={"file": ("dup.pdf", lecture_pdf, "application/pdf")})
        client.post("/documents", files={"file": ("dup2.pdf", lecture_pdf, "application/pdf")})
        client.post("/documents", files={"file": ("scan.pdf", no_text_pdf, "application/pdf")})
    _drain(engine, redis_client, blobstore)

    with engine.connect() as conn:
        stuck = conn.execute(
            text(
                "select count(*) from documents d where d.status = 'UPLOADED' "
                "and not exists (select 1 from outbox o where o.sent_at is null)"
            )
        ).scalar()
        assert stuck == 0

        duplicated = conn.execute(
            text(
                "select count(*) from ("
                "select event_type, payload->'payload'->>'document_id' as doc "
                "from outbox group by 1, 2 having count(*) > 1) t"
            )
        ).scalar()
        assert duplicated == 0

        terminal = conn.execute(
            text("select count(*) from documents where status in ('EXTRACTED', 'FAILED')")
        ).scalar()
        total = conn.execute(text("select count(*) from documents")).scalar()
        assert terminal == total == 6

        unsent = conn.execute(
            text(
                "select count(*) from outbox "
                "where event_type = 'document.uploaded' and sent_at is null"
            )
        ).scalar()
        assert unsent == 0
