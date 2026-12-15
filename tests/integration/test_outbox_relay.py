import contextlib
import threading
from typing import Any
from uuid import uuid4

import pytest
import redis as redis_lib
from redis.client import Pipeline
from sqlalchemy import Engine, text

from retenera_core.events import DocumentExtracted, DocumentUploaded, make_event
from retenera_core.outbox import (
    claim_due_webhook_deliveries,
    enqueue,
    enqueue_webhook_delivery,
    mark_webhook_delivered,
    mark_webhook_failed,
)
from retenera_relay.relay import Relay


def _enqueue(engine: Engine, count: int) -> None:
    with engine.begin() as conn:
        for _ in range(count):
            event = make_event(
                DocumentUploaded(
                    document_id=uuid4(), object_key="k", filename="f.pdf", content_hash="h"
                ),
                user_id=uuid4(),
            )
            enqueue(conn, event)


def test_publishes_each_event_once(
    clean: None, engine: Engine, redis_client: "redis_lib.Redis[str]"
) -> None:
    _enqueue(engine, 3)
    relay = Relay(engine, redis_client)
    assert relay.publish_batch() == 3
    assert relay.publish_batch() == 0
    assert redis_client.xlen("events.document") == 3


def test_outbox_is_not_acknowledged_without_local_aof_fsync(
    clean: None,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    monkeypatch: "pytest.MonkeyPatch",
) -> None:
    _enqueue(engine, 1)

    original_execute = Pipeline.execute

    def no_local_fsync(pipeline: Pipeline, raise_on_error: bool = True) -> list[Any]:
        results = original_execute(pipeline, raise_on_error=raise_on_error)
        results[-1] = [0, 0]
        return results

    monkeypatch.setattr(Pipeline, "execute", no_local_fsync)
    relay = Relay(engine, redis_client)
    with pytest.raises(redis_lib.exceptions.RedisError, match="AOF fsync"):
        relay.publish_batch()

    with engine.connect() as conn:
        unsent = conn.execute(
            text("select count(*) from outbox where sent_at is null")
        ).scalar_one()
    assert unsent == 1
    # The Redis write may already exist; retry semantics remain at-least-once.
    assert redis_client.xlen("events.document") == 1


def test_redis_confirms_local_aof_fsync(redis_client: "redis_lib.Redis[str]") -> None:
    persistence = redis_client.info("persistence")
    assert int(persistence["aof_enabled"]) == 1
    local_fsynced, _replicas_fsynced = redis_client.execute_command("WAITAOF", 1, 0, 1000)
    assert int(local_fsynced) >= 1


def test_concurrent_relays_never_publish_duplicates(
    clean: None, engine: Engine, redis_client: "redis_lib.Redis[str]"
) -> None:
    _enqueue(engine, 60)
    relays = [Relay(engine, redis_client, batch=7) for _ in range(3)]

    errors: list[Exception] = []

    def drain(relay: Relay) -> None:
        try:
            while relay.publish_batch():
                pass
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=drain, args=(r,)) for r in relays]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, f"relay worker failed: {errors!r}"
    assert redis_client.xlen("events.document") == 60
    with engine.connect() as conn:
        unsent = conn.execute(text("select count(*) from outbox where sent_at is null")).scalar()
    assert unsent == 0


def test_events_stay_in_outbox_while_redis_is_down(clean: None, engine: Engine) -> None:
    _enqueue(engine, 2)
    dead: redis_lib.Redis[str] = redis_lib.Redis(
        host="localhost", port=1, decode_responses=True, socket_connect_timeout=0.2
    )
    relay = Relay(engine, dead)
    with contextlib.suppress(redis_lib.exceptions.RedisError):
        relay.publish_batch()
    with engine.connect() as conn:
        unsent = conn.execute(text("select count(*) from outbox where sent_at is null")).scalar()
    assert unsent == 2


def test_expired_webhook_lease_fences_stale_relay_results(clean: None, engine: Engine) -> None:
    event = make_event(
        DocumentExtracted(
            document_id=uuid4(),
            page_count=1,
            char_count=20,
            text_key="text/fence.txt",
        ),
        user_id=uuid4(),
    )
    with engine.begin() as conn:
        enqueue(conn, event)
        enqueue_webhook_delivery(
            conn,
            event_id=event.id,
            destination="n8n:doc_ready",
            url="http://n8n:5678/webhook/doc-ready",
            payload_json=event.model_dump_json(),
            max_attempts=2,
        )

    with engine.begin() as conn:
        first_claim = claim_due_webhook_deliveries(conn, 1, lease_seconds=60.0)
    assert len(first_claim) == 1
    first = first_claim[0]

    # Another relay cannot claim a delivery until its active lease expires.
    with engine.begin() as conn:
        assert claim_due_webhook_deliveries(conn, 1, lease_seconds=60.0) == []
        conn.execute(
            text(
                "update webhook_deliveries set lease_expires_at = now() - interval '1 second' "
                "where id = :id"
            ),
            {"id": first.id},
        )

    # The expired delivery is reclaimable, but ownership changes with a new token.
    with engine.begin() as conn:
        second_claim = claim_due_webhook_deliveries(conn, 1, lease_seconds=60.0)
    assert len(second_claim) == 1
    second = second_claim[0]
    assert second.id == first.id
    assert second.lease_token != first.lease_token

    with engine.begin() as conn:
        assert mark_webhook_delivered(conn, first.id, first.lease_token) is False
        stale_failure = mark_webhook_failed(
            conn,
            first.id,
            lease_token=first.lease_token,
            error="late failure from expired owner",
            attempt_count=0,
            max_attempts=1,
        )
        assert stale_failure == "stale"

    # A's stale success and failure cannot overwrite B's current lease or attempt count.
    with engine.connect() as conn:
        current = conn.execute(
            text(
                "select status, attempt_count, lease_token, lease_expires_at "
                "from webhook_deliveries where id = :id"
            ),
            {"id": first.id},
        ).one()
    assert current.status == "pending"
    assert current.attempt_count == 0
    assert current.lease_token == second.lease_token
    assert current.lease_expires_at is not None

    with engine.begin() as conn:
        assert mark_webhook_delivered(conn, second.id, second.lease_token) is True

    with engine.connect() as conn:
        completed = conn.execute(
            text(
                "select status, attempt_count, lease_token, lease_expires_at "
                "from webhook_deliveries where id = :id"
            ),
            {"id": first.id},
        ).one()
    assert completed.status == "delivered"
    assert completed.attempt_count == 1
    assert completed.lease_token is None
    assert completed.lease_expires_at is None


def test_webhook_delivery_persists_retries_with_backoff_and_recovers(
    clean: None,
    engine: Engine,
    redis_client: "redis_lib.Redis[str]",
    monkeypatch: "pytest.MonkeyPatch",
) -> None:
    import httpx
    from fastapi.testclient import TestClient

    from retenera_api.main import create_app
    from retenera_core.blobstore import FilesystemBlobStore
    from retenera_core.events import DocumentExtracted

    with engine.begin() as conn:
        event = make_event(
            DocumentExtracted(
                document_id=uuid4(),
                page_count=2,
                char_count=120,
                text_key="text/doc.txt",
            ),
            user_id=uuid4(),
        )
        enqueue(conn, event)

    state = {"n8n_up": False, "calls": 0}

    def _fake_post(url: str, *, content: bytes, headers: dict, timeout: float):
        state["calls"] += 1
        if not state["n8n_up"]:
            raise httpx.ConnectError("n8n down")

        class _Resp:
            status_code = 200

            def raise_for_status(self) -> None:
                return None

        return _Resp()

    monkeypatch.setattr(httpx, "post", _fake_post)

    relay = Relay(
        engine,
        redis_client,
        doc_ready_webhook_url="http://n8n:5678/webhook/doc-ready",
        hmac_secret="secret-key",
        max_webhook_attempts=2,
        webhook_base_backoff_seconds=60.0,
    )

    # First pass: Redis succeeds, webhook fails -> durable row stays pending with attempt_count=1
    assert relay.publish_batch() == 1
    assert state["calls"] == 1
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "select id, status, attempt_count, last_error, delivered_at from webhook_deliveries"
            )
        ).one()
        assert row.status == "pending"
        assert row.attempt_count == 1
        assert "n8n down" in str(row.last_error)
        assert row.delivered_at is None

    # Immediate retry before backoff window elapses does not re-fire
    assert relay.deliver_pending_webhooks() == 0
    assert state["calls"] == 1

    # Second failure exhausts max_attempts=2 -> transitions to terminal 'failed'
    with engine.begin() as conn:
        conn.execute(text("update webhook_deliveries set next_attempt_at = now()"))
    assert relay.deliver_pending_webhooks() == 1
    assert state["calls"] == 2
    with engine.connect() as conn:
        row = conn.execute(text("select id, status, attempt_count from webhook_deliveries")).one()
        assert row.status == "failed"
        assert row.attempt_count == 2

    # Operator retries via API and n8n recovers -> transitions to 'delivered'
    store = FilesystemBlobStore(engine.url.database or "./data/blobs")
    app = create_app(engine=engine, redis_client=redis_client, blobstore=store)
    with TestClient(app) as client:
        ready = client.get("/ready").json()
        assert ready["webhook_deliveries"] == "degraded:failed=1"
        failed_list = client.get("/edge/webhook-deliveries", params={"status": "failed"}).json()
        assert len(failed_list) == 1
        with engine.begin() as conn:
            conn.execute(
                text(
                    "update webhook_deliveries set lease_token = gen_random_uuid(), "
                    "lease_expires_at = now() + interval '1 minute' where id = :id"
                ),
                {"id": row.id},
            )
        retry_resp = client.post(f"/edge/webhook-deliveries/{row.id}/retry")
        assert retry_resp.status_code == 200
        assert retry_resp.json()["status"] == "pending"

        with engine.connect() as conn:
            retry_state = conn.execute(
                text("select lease_token, lease_expires_at from webhook_deliveries where id = :id"),
                {"id": row.id},
            ).one()
        assert retry_state.lease_token is None
        assert retry_state.lease_expires_at is None

    state["n8n_up"] = True
    assert relay.deliver_pending_webhooks() == 1
    assert state["calls"] == 3
    with engine.connect() as conn:
        final_row = conn.execute(
            text("select status, delivered_at, last_error from webhook_deliveries")
        ).one()
        assert final_row.status == "delivered"
        assert final_row.delivered_at is not None
        assert final_row.last_error is None
