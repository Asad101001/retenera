from redis import Redis
from sqlalchemy import Engine, create_engine

from retenera_core.config import get_settings


def make_engine(url: str | None = None) -> Engine:
    return create_engine(
        url or get_settings().database_url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
    )


def make_redis(url: str | None = None) -> "Redis[str]":
    return Redis.from_url(
        url or get_settings().redis_url,
        decode_responses=True,
        socket_timeout=15,
        socket_connect_timeout=5,
        health_check_interval=30,
    )
