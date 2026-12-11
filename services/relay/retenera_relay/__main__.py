import signal
import threading

from retenera_core.config import get_settings
from retenera_core.db import make_engine, make_redis
from retenera_core.logging import configure_logging, get_logger
from retenera_core.metrics import start_metrics_server
from retenera_core.tracing import setup_tracing
from retenera_relay.relay import Relay


def main() -> None:
    cfg = get_settings()
    configure_logging("retenera-relay", cfg.log_level)
    setup_tracing("retenera-relay", cfg.otel_endpoint)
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
        max_webhook_attempts=cfg.n8n_webhook_max_attempts,
        webhook_base_backoff_seconds=cfg.n8n_webhook_base_backoff_seconds,
        webhook_max_backoff_seconds=cfg.n8n_webhook_max_backoff_seconds,
    )
    get_logger("retenera.relay").info("relay_started")
    relay.run_forever(stop, cfg.relay_poll_seconds)


if __name__ == "__main__":
    main()
