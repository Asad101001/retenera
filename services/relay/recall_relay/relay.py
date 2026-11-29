import time
from typing import Any

from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from recall_core.logging import get_logger
from recall_core.metrics import OUTBOX_PUBLISHED, OUTBOX_UNSENT
from recall_core.outbox import claim_unsent, count_unsent, mark_sent

log = get_logger("recall.relay")


class Relay:
    def __init__(self, engine: Engine, redis_client: "Redis[str]", batch: int = 100) -> None:
        self.engine = engine
        self.redis = redis_client
        self.batch = batch

    def publish_batch(self) -> int:
        with self.engine.begin() as conn:
            rows = claim_unsent(conn, self.batch)
            if not rows:
                return 0
            pipe = self.redis.pipeline(transaction=False)
            for row in rows:
                pipe.xadd(row.stream, {"event": row.body})
            pipe.execute()
            mark_sent(conn, [row.id for row in rows])
        for row in rows:
            OUTBOX_PUBLISHED.labels(row.event_type).inc()
        log.info("outbox_published", count=len(rows))
        return len(rows)

    def run_forever(self, stop: Any, poll_seconds: float = 0.5) -> None:
        last_gauge = 0.0
        while not stop.is_set():
            try:
                published = self.publish_batch()
                if time.monotonic() - last_gauge > 5:
                    with self.engine.connect() as conn:
                        OUTBOX_UNSENT.set(count_unsent(conn))
                    last_gauge = time.monotonic()
                if published == 0:
                    stop.wait(poll_seconds)
            except (RedisError, SQLAlchemyError) as exc:
                log.warning("relay_dependency_unavailable", error=str(exc))
                stop.wait(1.0)
