from functools import lru_cache
from uuid import UUID

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", populate_by_name=True)

    service_name: str = "retenera"
    log_level: str = "INFO"
    database_url: str = "postgresql+psycopg://retenera:retenera@localhost:5432/retenera"
    redis_url: str = "redis://localhost:6379/0"
    blob_backend: str = "minio"
    blob_fs_root: str = "./data/blobs"
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "retenera"
    minio_secret_key: str = "retenera-secret"
    minio_bucket: str = "retenera"
    minio_secure: bool = False
    default_user_id: UUID = UUID("00000000-0000-0000-0000-000000000001")
    max_upload_bytes: int = 50 * 1024 * 1024
    claim_idle_ms: int = 30000
    consumer_block_ms: int = 1000
    consumer_batch: int = 10
    relay_batch: int = 100
    relay_poll_seconds: float = 0.5
    metrics_port: int = 9100
    ingest_artificial_delay_seconds: float = 0.0
    ml_base_url: str = "http://localhost:8001"
    retrieval_rrf_k: int = 60
    retrieval_top_k: int = 5
    retrieval_rerank_pool: int = 20
    retrieval_entailment_threshold: float = 0.35
    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.0-flash"
    llm_timeout_seconds: float = 30.0
    otel_endpoint: str | None = Field(default=None, validation_alias="OTEL_EXPORTER_OTLP_ENDPOINT")
    n8n_doc_ready_webhook_url: str | None = None
    n8n_hmac_secret: str = ""
    allow_insecure_webhooks: bool = False
    n8n_webhook_timeout_seconds: float = 5.0
    n8n_webhook_max_attempts: int = 5
    n8n_webhook_base_backoff_seconds: float = 5.0
    n8n_webhook_max_backoff_seconds: float = 300.0
    max_deliveries: int = 5
    internal_api_token: str = ""
    reminder_bucket_hours: int = 6
    new_cards_per_request: int = 5

    @field_validator("otel_endpoint", "n8n_doc_ready_webhook_url")
    @classmethod
    def blank_to_none(cls, value: str | None) -> str | None:
        return value or None


@lru_cache
def get_settings() -> Settings:
    return Settings()
