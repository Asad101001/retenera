import os
import platform
import signal
import threading

from recall_analysis.handler import AnalysisHandler
from recall_core.config import get_settings
from recall_core.db import make_engine, make_redis
from recall_core.llm import GeminiProvider, GroqProvider, LLMGateway, LLMProvider
from recall_core.logging import configure_logging, get_logger
from recall_core.metrics import start_metrics_server
from recall_core.streams import StreamConsumer
from recall_core.tracing import setup_tracing


def main() -> None:
    cfg = get_settings()
    configure_logging("recall-analysis", cfg.log_level)
    setup_tracing("recall-analysis", cfg.otel_endpoint)
    start_metrics_server(cfg.metrics_port)
    redis_client = make_redis(cfg.redis_url)

    providers: list[LLMProvider] = []
    if cfg.groq_api_key:
        providers.append(GroqProvider(cfg.groq_api_key, cfg.groq_model, cfg.llm_timeout_seconds))
    if cfg.gemini_api_key:
        providers.append(
            GeminiProvider(cfg.gemini_api_key, cfg.gemini_model, cfg.llm_timeout_seconds)
        )
    gateway = LLMGateway(providers, redis=redis_client)
    handler = AnalysisHandler(gateway=gateway)

    consumer = StreamConsumer(
        redis_client=redis_client,
        engine=make_engine(cfg.database_url),
        stream="events.document",
        group="analysis",
        consumer=f"analysis-{platform.node() or 'host'}-{os.getpid()}",
        handlers={"document.embedded": handler.on_document_embedded},
        max_deliveries=cfg.max_deliveries,
        claim_idle_ms=cfg.claim_idle_ms,
        block_ms=cfg.consumer_block_ms,
        batch=cfg.consumer_batch,
    )
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    get_logger("recall.analysis").info("analysis_worker_started", consumer=consumer.consumer)
    consumer.run_forever(stop)


if __name__ == "__main__":
    main()
