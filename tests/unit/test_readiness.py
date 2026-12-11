from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from retenera_api.main import create_app
from retenera_core.blobstore import MinioBlobStore
from retenera_core.config import Settings


class _HealthyConn:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, stmt, params=None):
        res = MagicMock()
        res.scalar_one.return_value = 0
        return res


class _HealthyEngine:
    def connect(self):
        return _HealthyConn()


def _make_app(minio_client: MagicMock):
    redis_mock = MagicMock()
    redis_mock.ping.return_value = True
    store = MinioBlobStore(minio_client, "retenera-test")
    return create_app(
        engine=_HealthyEngine(),  # type: ignore[arg-type]
        redis_client=redis_mock,
        blobstore=store,
        settings=Settings(),
    )


def test_ready_returns_200_when_minio_bucket_exists() -> None:
    minio_mock = MagicMock()
    minio_mock.bucket_exists.return_value = True
    with TestClient(_make_app(minio_mock)) as client:
        resp = client.get("/ready")
        assert resp.status_code == 200
        body = resp.json()
        assert body["blobstore"] == "ok"
        assert body["webhook_deliveries"] == "ok"
        assert minio_mock.bucket_exists.call_count >= 1


def test_ready_returns_503_when_minio_bucket_missing_or_unreachable() -> None:
    minio_mock = MagicMock()
    minio_mock.bucket_exists.return_value = True
    with TestClient(_make_app(minio_mock)) as client:
        minio_mock.bucket_exists.return_value = False
        resp = client.get("/ready")
        assert resp.status_code == 503
        assert resp.json()["blobstore"] == "error: BucketNotFound"

        minio_mock.bucket_exists.side_effect = ConnectionError("minio down")
        resp = client.get("/ready")
        assert resp.status_code == 503
        assert resp.json()["blobstore"] == "error: ConnectionError"
