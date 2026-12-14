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

# Keep the source-message mapping alongside the DLQ stream so retries after a
# partial failure cannot create multiple copies of the same dead-letter entry.
_SEND_TO_DLQ = """
local existing = redis.call('HGET', KEYS[1], ARGV[1])
if existing then
    return existing
end
local fields = {}
for i = 2, #ARGV, 2 do
    table.insert(fields, ARGV[i])
    table.insert(fields, ARGV[i + 1])
end
local id = redis.call('XADD', KEYS[2], '*', unpack(fields))
redis.call('HSET', KEYS[1], ARGV[1], id)
return id
"""


def dlq_stream(original_stream: str) -> str:
    """Return the DLQ stream name for a given source stream."""
    return f"{DLQ_PREFIX}{original_stream}"


def send_to_dlq(
    redis: Redis[str],
    original_stream: str,
    message: dict[str, str],
    error: str,
    attempts: int,
    *,
    source_message_id: str | None = None,
) -> None:
    """Write a failed message to its DLQ stream.

    When the source Redis message ID is supplied, the write is idempotent. This
    matters when a worker successfully writes to the DLQ but fails before it
    can acknowledge the original message.
    """
    dlq = dlq_stream(original_stream)
    fields = dict(message)
    fields["dlq_error"] = error[:2000]
    fields["dlq_attempts"] = str(attempts)

    if source_message_id is None:
        redis.xadd(dlq, fields)
    else:
        fields["dlq_source_id"] = source_message_id
        mapping_key = f"{dlq}:source_ids"
        args: list[str] = [source_message_id]
        for key, value in fields.items():
            args.extend((key, value))
        redis.eval(  # type: ignore[no-untyped-call]
            _SEND_TO_DLQ, 2, mapping_key, dlq, *args
        )

    log.warning("event_sent_to_dlq", stream=dlq, error=error[:200], attempts=attempts)


_REPLAY_DLQ_ENTRY = """
local fields = {}
for i = 3, #ARGV, 2 do
    table.insert(fields, ARGV[i])
    table.insert(fields, ARGV[i + 1])
end
local replay_id = redis.call('XADD', KEYS[1], '*', unpack(fields))
redis.call('XDEL', KEYS[2], ARGV[1])
if ARGV[2] ~= '' then
    redis.call('HDEL', KEYS[3], ARGV[2])
end
return replay_id
"""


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
    mapping_key = f"{dlq}:source_ids"
    for msg_id, fields in entries:
        replay_fields = {k: v for k, v in fields.items() if not k.startswith("dlq_")}
        source_id = fields.get("dlq_source_id", "")
        args: list[str] = [msg_id, source_id]
        for key, value in replay_fields.items():
            args.extend((key, value))
        redis.eval(  # type: ignore[no-untyped-call]
            _REPLAY_DLQ_ENTRY, 3, original_stream, dlq, mapping_key, *args
        )
        replayed += 1
    if replayed:
        log.info("dlq_replayed", stream=original_stream, count=replayed)
    return replayed
