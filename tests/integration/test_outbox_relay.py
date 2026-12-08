import contextlib
import threading
from uuid import uuid4

import redis as redis_lib
from sqlalchemy import Engine, text

from retenera_core.events import DocumentUploaded, make_event
from retenera_core.outbox import enqueue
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


def test_concurrent_relays_never_publish_duplicates(
    clean: None, engine: Engine, redis_client: "redis_lib.Redis[str]"
) -> None:
    _enqueue(engine, 60)
    relays = [Relay(engine, redis_client, batch=7) for _ in range(3)]

    def drain(relay: Relay) -> None:
        while relay.publish_batch():
            pass

    threads = [threading.Thread(target=drain, args=(r,)) for r in relays]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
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
