import os
import platform
import signal
import threading

from recall_core.blobstore import make_blobstore
from recall_core.config import get_settings
from recall_core.db import make_engine, make_redis
from recall_core.events import Event
from recall_core.logging import configure_logging, get_logger
from recall_core.metrics import start_metrics_server
from recall_core.streams import PostHook, StreamConsumer
from recall_core.tracing import setup_tracing
from recall_core.webhooks import send_signed_webhook
from recall_ingest.handler import IngestHandler


def main() -> None:
    cfg = get_settings()
    configure_logging("recall-ingest", cfg.log_level)
    setup_tracing("recall-ingest", cfg.otel_endpoint)
    start_metrics_server(cfg.metrics_port)
    blobstore = make_blobstore(cfg)
    blobstore.ensure()
    handler = IngestHandler(blobstore, cfg.ingest_artificial_delay_seconds)

    post_hooks: dict[str, PostHook] = {}
    if cfg.n8n_doc_ready_webhook_url:
        webhook_url = cfg.n8n_doc_ready_webhook_url

        def notify_n8n(event: Event) -> None:
            send_signed_webhook(
                webhook_url,
                cfg.n8n_hmac_secret,
                event,
                timeout=cfg.n8n_webhook_timeout_seconds,
            )

        post_hooks["document.extracted"] = notify_n8n

    consumer = StreamConsumer(
        redis_client=make_redis(cfg.redis_url),
        engine=make_engine(cfg.database_url),
        stream="events.document",
        group="ingest",
        consumer=f"ingest-{platform.node() or 'host'}-{os.getpid()}",
        handlers={"document.uploaded": handler.on_document_uploaded},
        post_hooks=post_hooks,
        claim_idle_ms=cfg.claim_idle_ms,
        block_ms=cfg.consumer_block_ms,
        batch=cfg.consumer_batch,
    )
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    get_logger("recall.ingest").info("ingest_worker_started", consumer=consumer.consumer)
    consumer.run_forever(stop)


if __name__ == "__main__":
    main()
