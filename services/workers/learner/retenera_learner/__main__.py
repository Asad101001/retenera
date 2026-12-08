import os
import platform
import signal
import threading

from retenera_core.config import get_settings
from retenera_core.db import make_engine, make_redis
from retenera_core.logging import configure_logging, get_logger
from retenera_core.metrics import start_metrics_server
from retenera_core.streams import StreamConsumer
from retenera_core.tracing import setup_tracing
from retenera_learner.handler import LearnerHandler


def main() -> None:
    cfg = get_settings()
    configure_logging("retenera-learner", cfg.log_level)
    setup_tracing("retenera-learner", cfg.otel_endpoint)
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
    get_logger("retenera.learner").info("learner_worker_started", consumer=consumer.consumer)
    consumer.run_forever(stop)


if __name__ == "__main__":
    main()
