import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from redis import Redis
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import Connection, Engine, text

from retenera_core.dlq import send_to_dlq
from retenera_core.events import Event
from retenera_core.logging import correlation_context, get_logger
from retenera_core.metrics import DEAD_LETTERED, EVENTS_PROCESSED, HANDLER_SECONDS, STREAM_PENDING
from retenera_core.tracing import span

Handler = Callable[[Connection, Event], None]


@dataclass(frozen=True)
class PhasedHandler:
    """Run slow external work between short preparation and commit transactions."""

    prepare: Callable[[Connection, Event], Any]
    infer: Callable[[Any], Any]
    commit: Callable[[Connection, Event, Any], None]


HandlerSpec = Handler | PhasedHandler
PostHook = Callable[[Event], None]
DeadLetterHook = Callable[[Connection, Event, str], None]
Message = tuple[str, dict[str, str] | None]

log = get_logger("retenera.streams")


class DeadLetter(Exception):
    def __init__(self, error: str, attempts: int = 0) -> None:
        super().__init__(error)
        self.error = error
        self.attempts = attempts


class StreamConsumer:
    def __init__(
        self,
        *,
        redis_client: "Redis[str]",
        engine: Engine,
        stream: str,
        group: str,
        consumer: str,
        handlers: dict[str, HandlerSpec],
        post_hooks: dict[str, PostHook] | None = None,
        on_dead_letter: DeadLetterHook | None = None,
        max_deliveries: int = 5,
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
        self.on_dead_letter = on_dead_letter
        self.max_deliveries = max_deliveries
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
            self._handle(msg_id, fields, redelivered=True)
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

    def _delivery_count(self, msg_id: str) -> int:
        entries = self.redis.xpending_range(
            self.stream, self.group, min=msg_id, max=msg_id, count=1
        )
        return int(entries[0]["times_delivered"]) if entries else 0

    def _dead_letter(
        self,
        msg_id: str,
        fields: dict[str, str] | None,
        event: Event | None,
        error: str,
        attempts: int,
    ) -> bool:
        # Persist the application state first. If this fails, leave the source
        # message pending so the hook can be retried instead of losing the event.
        if event is not None and self.on_dead_letter is not None:
            try:
                with self.engine.begin() as conn:
                    self.on_dead_letter(conn, event, error)
            except Exception:
                log.exception("dead_letter_hook_failed", event_id=str(event.id))
                return False

        # The DLQ write is idempotent by source message ID. If Redis fails, the
        # source message remains pending and a later delivery can safely retry.
        send_to_dlq(
            self.redis,
            self.stream,
            dict(fields or {}),
            error,
            attempts,
            source_message_id=msg_id,
        )
        self._ack(msg_id)
        reason = "max_deliveries" if error.startswith("max deliveries") else "handler"
        DEAD_LETTERED.labels(self.group, reason).inc()
        EVENTS_PROCESSED.labels(
            self.group, event.type if event else "unknown", "dead_lettered"
        ).inc()
        return True

    def _handle(
        self, msg_id: str, fields: dict[str, str] | None, *, redelivered: bool = False
    ) -> None:
        raw = (fields or {}).get("event")
        if raw is None:
            log.error("malformed_message", stream=self.stream, message_id=msg_id)
            self._dead_letter(msg_id, fields, None, "malformed message: missing event field", 1)
            return
        try:
            event = Event.model_validate_json(raw)
        except ValidationError as exc:
            log.error("malformed_event", stream=self.stream, message_id=msg_id, error=str(exc))
            self._dead_letter(msg_id, fields, None, f"malformed event: {exc}", 1)
            return
        handler = self.handlers.get(event.type)
        post_hook = self.post_hooks.get(event.type)
        if handler is None and post_hook is None:
            EVENTS_PROCESSED.labels(self.group, event.type, "ignored").inc()
            self._ack(msg_id)
            return
        if redelivered:
            deliveries = self._delivery_count(msg_id)
            if deliveries > self.max_deliveries:
                self._dead_letter(
                    msg_id, fields, event, f"max deliveries exceeded ({deliveries})", deliveries
                )
                return
        outcome = "error"
        started = time.monotonic()
        fresh = 0
        with correlation_context(event.correlation_id):
            with span(f"consume {event.type}", event.traceparent, {"group": self.group}):
                try:
                    if isinstance(handler, PhasedHandler):
                        # Avoid repeating expensive inference on ordinary redelivery. The
                        # commit transaction checks again to protect concurrent consumers.
                        with self.engine.connect() as conn:
                            already_processed = (
                                conn.execute(
                                    text(
                                        "select 1 from processed_events "
                                        "where consumer = :consumer and event_id = :event_id"
                                    ),
                                    {"consumer": self.group, "event_id": event.id},
                                ).first()
                                is not None
                            )
                        if already_processed:
                            outcome = "duplicate"
                        else:
                            with self.engine.connect() as conn:
                                prepared = handler.prepare(conn, event)
                            inferred = handler.infer(prepared)
                            with self.engine.begin() as conn:
                                fresh = conn.execute(
                                    text(
                                        "insert into processed_events (consumer, event_id) "
                                        "values (:consumer, :event_id) on conflict do nothing"
                                    ),
                                    {"consumer": self.group, "event_id": event.id},
                                ).rowcount
                                if fresh:
                                    handler.commit(conn, event, inferred)
                            outcome = "processed" if fresh else "duplicate"
                    else:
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
                except DeadLetter as exc:
                    self._dead_letter(msg_id, fields, event, exc.error, exc.attempts)
                    return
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
