import os
import platform
import signal
import threading

from retenera_core.blobstore import make_blobstore
from retenera_core.config import get_settings
from retenera_core.db import make_engine, make_redis
from retenera_core.logging import configure_logging, get_logger
from retenera_core.metrics import start_metrics_server
from retenera_core.streams import StreamConsumer
from retenera_core.tracing import setup_tracing
from retenera_ingest.handler import IngestHandler


def main() -> None:
    cfg = get_settings()
    configure_logging("retenera-ingest", cfg.log_level)
    setup_tracing("retenera-ingest", cfg.otel_endpoint)
    start_metrics_server(cfg.metrics_port)
    redis_client = make_redis(cfg.redis_url)
    blobstore = make_blobstore(cfg)
    blobstore.ensure()
    ml_base_url = getattr(cfg, "ml_base_url", "http://ml:8001")
    handler = IngestHandler(
        blobstore=blobstore,
        ml_base_url=ml_base_url,
        artificial_delay_seconds=cfg.ingest_artificial_delay_seconds,
        redis=redis_client,
    )

    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=make_engine(cfg.database_url),
        stream="events.document",
        group="ingest",
        consumer=f"ingest-{platform.node() or 'host'}-{os.getpid()}",
        handlers={
            "document.uploaded": handler.on_document_uploaded,
            "document.extracted": handler.on_document_extracted,
            "document.chunked": handler.on_document_chunked,
        },
        on_dead_letter=handler.on_dead_letter,
        max_deliveries=cfg.max_deliveries,
        claim_idle_ms=cfg.claim_idle_ms,
        block_ms=cfg.consumer_block_ms,
        batch=cfg.consumer_batch,
    )
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    get_logger("retenera.ingest").info("ingest_worker_started", consumer=consumer.consumer)
    consumer.run_forever(stop)


if __name__ == "__main__":
    main()
