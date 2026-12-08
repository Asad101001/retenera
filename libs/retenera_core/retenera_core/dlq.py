"""Dead-letter queue helpers (DLQ).

Events that fail after all retries are routed to a dead-letter stream so
they can be inspected and replayed later without blocking the main consumer.

Stream name: ``dlq.<original_stream>``
Message fields: same as the original event plus ``dlq_error``, ``dlq_attempts``.
"""

from __future__ import annotations

from redis import Redis

from retenera_core.logging import get_logger

log = get_logger("retenera.dlq")

DLQ_PREFIX = "dlq."


def dlq_stream(original_stream: str) -> str:
    """Return the DLQ stream name for a given source stream."""
    return f"{DLQ_PREFIX}{original_stream}"


def send_to_dlq(
    redis: Redis[str],
    original_stream: str,
    message: dict[str, str],
    error: str,
    attempts: int,
) -> None:
    """Write a failed message to its DLQ stream."""
    dlq = dlq_stream(original_stream)
    fields = dict(message)
    fields["dlq_error"] = error[:2000]
    fields["dlq_attempts"] = str(attempts)
    redis.xadd(dlq, fields)
    log.warning("event_sent_to_dlq", stream=dlq, error=error[:200], attempts=attempts)


def replay_dlq(
    redis: Redis[str],
    original_stream: str,
    *,
    batch: int = 100,
) -> int:
    """Move up to *batch* DLQ entries back to the original stream.

    Returns the number of messages replayed.
    """
    dlq = dlq_stream(original_stream)
    entries = redis.xrange(dlq, count=batch)
    replayed = 0
    for msg_id, fields in entries:
        replay_fields = {k: v for k, v in fields.items() if not k.startswith("dlq_")}
        redis.xadd(original_stream, replay_fields)
        redis.xdel(dlq, msg_id)
        replayed += 1
    if replayed:
        log.info("dlq_replayed", stream=original_stream, count=replayed)
    return replayed
