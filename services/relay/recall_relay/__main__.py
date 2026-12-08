import signal
import threading

from recall_core.config import get_settings
from recall_core.db import make_engine, make_redis
from recall_core.logging import configure_logging, get_logger
from recall_core.metrics import start_metrics_server
from recall_core.tracing import setup_tracing
from recall_relay.relay import Relay


def main() -> None:
    cfg = get_settings()
    configure_logging("recall-relay", cfg.log_level)
    setup_tracing("recall-relay", cfg.otel_endpoint)
    start_metrics_server(cfg.metrics_port)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    relay = Relay(
        make_engine(cfg.database_url),
        make_redis(cfg.redis_url),
        cfg.relay_batch,
        doc_ready_webhook_url=cfg.n8n_doc_ready_webhook_url,
        hmac_secret=cfg.n8n_hmac_secret,
        webhook_timeout_seconds=cfg.n8n_webhook_timeout_seconds,
    )
    get_logger("recall.relay").info("relay_started")
    relay.run_forever(stop, cfg.relay_poll_seconds)


if __name__ == "__main__":
    main()
