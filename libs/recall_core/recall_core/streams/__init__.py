import time
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError
from redis import Redis
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import Connection, Engine, text

from recall_core.events import Event
from recall_core.logging import correlation_context, get_logger
from recall_core.metrics import EVENTS_PROCESSED, HANDLER_SECONDS, STREAM_PENDING
from recall_core.tracing import span

Handler = Callable[[Connection, Event], None]
PostHook = Callable[[Event], None]
Message = tuple[str, dict[str, str] | None]

log = get_logger("recall.streams")


class StreamConsumer:
    def __init__(
        self,
        *,
        redis_client: "Redis[str]",
        engine: Engine,
        stream: str,
        group: str,
        consumer: str,
        handlers: dict[str, Handler],
        post_hooks: dict[str, PostHook] | None = None,
        claim_idle_ms: int = 30000,
        block_ms: int = 1000,
        batch: int = 10,
    ) -> None:
        self.redis = redis_client
        self.engine = engine
        self.stream = stream
        self.group = group
        self.consumer = consumer
        self.handlers = handlers
        self.post_hooks = post_hooks or {}
        self.claim_idle_ms = claim_idle_ms
        self.block_ms = block_ms
        self.batch = batch

    def ensure_group(self) -> None:
        try:
            self.redis.xgroup_create(self.stream, self.group, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def run_once(self, *, block: bool = True) -> int:
        handled = 0
        for msg_id, fields in self._claim_stale():
            self._handle(msg_id, fields)
            handled += 1
        for msg_id, fields in self._read_new(block):
            self._handle(msg_id, fields)
            handled += 1
        return handled

    def run_forever(self, stop: Any) -> None:
        self.ensure_group_with_retry(stop)
        last_gauge = 0.0
        while not stop.is_set():
            try:
                self.run_once()
                if time.monotonic() - last_gauge > 5:
                    self._update_pending_gauge()
                    last_gauge = time.monotonic()
            except RedisError as exc:
                log.warning("redis_unavailable", error=str(exc))
                stop.wait(1.0)

    def ensure_group_with_retry(self, stop: Any) -> None:
        while not stop.is_set():
            try:
                self.ensure_group()
                return
            except RedisError as exc:
                log.warning("redis_unavailable", error=str(exc))
                stop.wait(1.0)

    def pending_count(self) -> int:
        info = self.redis.xpending(self.stream, self.group)
        return int(info["pending"]) if info else 0

    def _update_pending_gauge(self) -> None:
        STREAM_PENDING.labels(self.stream, self.group).set(self.pending_count())

    def _claim_stale(self) -> list[Message]:
        result = self.redis.xautoclaim(
            self.stream,
            self.group,
            self.consumer,
            min_idle_time=self.claim_idle_ms,
            start_id="0-0",
            count=self.batch,
        )
        return [(m[0], m[1]) for m in result[1]]

    def _read_new(self, block: bool) -> list[Message]:
        response = self.redis.xreadgroup(
            self.group,
            self.consumer,
            {self.stream: ">"},
            count=self.batch,
            block=self.block_ms if block else None,
        )
        messages: list[Message] = []
        for _stream, entries in response or []:
            messages.extend((entry[0], entry[1]) for entry in entries)
        return messages

    def _ack(self, msg_id: str) -> None:
        self.redis.xack(self.stream, self.group, msg_id)

    def _handle(self, msg_id: str, fields: dict[str, str] | None) -> None:
        raw = (fields or {}).get("event")
        if raw is None:
            log.error("malformed_message", stream=self.stream, message_id=msg_id)
            EVENTS_PROCESSED.labels(self.group, "unknown", "malformed").inc()
            self._ack(msg_id)
            return
        try:
            event = Event.model_validate_json(raw)
        except ValidationError as exc:
            log.error("malformed_event", stream=self.stream, message_id=msg_id, error=str(exc))
            EVENTS_PROCESSED.labels(self.group, "unknown", "malformed").inc()
            self._ack(msg_id)
            return
        handler = self.handlers.get(event.type)
        post_hook = self.post_hooks.get(event.type)
        if handler is None and post_hook is None:
            EVENTS_PROCESSED.labels(self.group, event.type, "ignored").inc()
            self._ack(msg_id)
            return
        outcome = "error"
        started = time.monotonic()
        fresh = 0
        with correlation_context(event.correlation_id):
            with span(f"consume {event.type}", event.traceparent, {"group": self.group}):
                try:
                    with self.engine.begin() as conn:
                        fresh = conn.execute(
                            text(
                                "insert into processed_events (consumer, event_id) "
                                "values (:consumer, :event_id) on conflict do nothing"
                            ),
                            {"consumer": self.group, "event_id": event.id},
                        ).rowcount
                        if fresh and handler is not None:
                            handler(conn, event)
                    outcome = "processed" if fresh else "duplicate"
                except Exception:
                    log.exception(
                        "handler_failed",
                        event_id=str(event.id),
                        event_type=event.type,
                        message_id=msg_id,
                    )
                    EVENTS_PROCESSED.labels(self.group, event.type, "error").inc()
                    return
                finally:
                    HANDLER_SECONDS.labels(self.group, event.type).observe(
                        time.monotonic() - started
                    )
            if fresh and post_hook is not None:
                try:
                    post_hook(event)
                except Exception:
                    log.exception(
                        "post_hook_failed",
                        event_id=str(event.id),
                        event_type=event.type,
                    )
            self._ack(msg_id)
            EVENTS_PROCESSED.labels(self.group, event.type, outcome).inc()
            log.info(
                "event_handled", event_id=str(event.id), event_type=event.type, outcome=outcome
            )
