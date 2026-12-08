#!/usr/bin/env python3
"""Replay dead-letter queue messages back to the original stream.

Usage::

    python scripts/replay_dlq.py --stream events.document [--batch 100] [--dry-run]
"""

import argparse
import sys

from retenera_core.config import get_settings
from retenera_core.db import make_redis
from retenera_core.dlq import dlq_stream, replay_dlq


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay DLQ messages")
    parser.add_argument(
        "--stream", required=True, help="Original stream name, e.g. events.document"
    )
    parser.add_argument("--batch", type=int, default=100, help="Max messages per run (default 100)")
    parser.add_argument(
        "--dry-run", action="store_true", help="Print DLQ contents without replaying"
    )
    args = parser.parse_args()

    cfg = get_settings()
    redis = make_redis(cfg.redis_url)

    if args.dry_run:
        dlq = dlq_stream(args.stream)
        entries = redis.xrange(dlq, count=args.batch)
        if not entries:
            print(f"DLQ '{dlq}' is empty.")
            return 0
        print(f"DLQ '{dlq}' has {len(entries)} entries (showing up to {args.batch}):")
        for msg_id, fields in entries:
            err = fields.get("dlq_error", "")
            attempts = fields.get("dlq_attempts", "?")
            print(f"  {msg_id}: error={err!r}  attempts={attempts}")
        return 0

    replayed = replay_dlq(redis, args.stream, batch=args.batch)
    print(f"Replayed {replayed} messages from DLQ to '{args.stream}'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
