import signal
import threading

from retenera_agent.worker import AgentWorker
from retenera_core.config import get_settings
from retenera_core.db import make_engine, make_redis
from retenera_core.llm import GeminiProvider, GroqProvider, LLMGateway, LLMProvider
from retenera_core.logging import configure_logging, get_logger
from retenera_core.metrics import start_metrics_server
from retenera_core.tracing import setup_tracing


def main() -> None:
    cfg = get_settings()
    configure_logging("retenera-agent", cfg.log_level)
    setup_tracing("retenera-agent", cfg.otel_endpoint)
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
    worker = AgentWorker(
        make_engine(cfg.database_url), gateway=gateway, ml_base_url=cfg.ml_base_url
    )

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    get_logger("retenera.agent").info("agent_worker_started", worker=worker.worker_id)
    worker.run_forever(stop)


if __name__ == "__main__":
    main()
