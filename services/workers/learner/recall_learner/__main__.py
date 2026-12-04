import os
import platform
import signal
import threading

from recall_core.config import get_settings
from recall_core.db import make_engine, make_redis
from recall_core.logging import configure_logging, get_logger
from recall_core.metrics import start_metrics_server
from recall_core.streams import StreamConsumer
from recall_core.tracing import setup_tracing
from recall_learner.handler import LearnerHandler


def main() -> None:
    cfg = get_settings()
    configure_logging("recall-learner", cfg.log_level)
    setup_tracing("recall-learner", cfg.otel_endpoint)
    start_metrics_server(cfg.metrics_port)
    handler = LearnerHandler()
    consumer = StreamConsumer(
        redis_client=make_redis(cfg.redis_url),
        engine=make_engine(cfg.database_url),
        stream="events.attempt",
        group="learner",
        consumer=f"learner-{platform.node() or 'host'}-{os.getpid()}",
        handlers={"attempt.submitted": handler.on_attempt_submitted},
        max_deliveries=cfg.max_deliveries,
        claim_idle_ms=cfg.claim_idle_ms,
        block_ms=cfg.consumer_block_ms,
        batch=cfg.consumer_batch,
    )
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    get_logger("recall.learner").info("learner_worker_started", consumer=consumer.consumer)
    consumer.run_forever(stop)


if __name__ == "__main__":
    main()
