"""Unit tests for ingest handler with mocked blobstore and httpx."""

from __future__ import annotations

from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

from recall_ingest.handler import IngestHandler

DOCUMENT_ID = UUID("11111111-1111-1111-1111-111111111111")
USER_ID = UUID("00000000-0000-0000-0000-000000000001")


def _make_event(event_type: str, payload: dict[str, object]) -> MagicMock:
    evt = MagicMock()
    evt.type = event_type
    evt.id = uuid4()
    evt.user_id = USER_ID
    evt.payload = payload
    return evt


def _make_conn(status: str = "EXTRACTED", text_key: str = "text/doc.txt") -> MagicMock:
    row = MagicMock()
    row.status = status
    row.text_key = text_key
    result = MagicMock()
    result.one_or_none.return_value = row
    result.fetchall.return_value = [
        MagicMock(id=uuid4(), seq=0, text="Hello world. This is a test passage.")
    ]
    result.rowcount = 1
    conn = MagicMock()
    conn.execute.return_value = result
    return conn


class TestOnDocumentChunked:
    """Handler.on_document_chunked — ML call path."""

    def _handler(self) -> IngestHandler:
        blob = MagicMock()
        return IngestHandler(blobstore=blob, ml_base_url="http://ml-test:8001")

    def test_happy_path_calls_embed_and_updates_db(self) -> None:
        handler = self._handler()
        conn = _make_conn()
        event = _make_event(
            "document.chunked",
            {"document_id": str(DOCUMENT_ID), "chunk_count": 1, "text_key": "text/doc.txt"},
        )

        fake_embedding = [[0.1] * 384]
        with (
            patch.object(handler, "_call_embed", return_value=fake_embedding) as mock_embed,
            patch("recall_ingest.handler.enqueue") as mock_enqueue,
        ):
            handler.on_document_chunked(conn, event)

        mock_embed.assert_called_once()
        mock_enqueue.assert_called_once()

    def test_ml_failure_routes_to_dlq(self) -> None:
        handler = self._handler()
        redis_mock = MagicMock()
        handler._redis = redis_mock
        conn = _make_conn()
        event = _make_event(
            "document.chunked",
            {"document_id": str(DOCUMENT_ID), "chunk_count": 1, "text_key": "text/doc.txt"},
        )

        with (
            patch.object(handler, "_call_embed", side_effect=OSError("ml down")),
            patch("recall_ingest.handler.send_to_dlq") as mock_dlq,
            patch("time.sleep"),
        ):
            handler.on_document_chunked(conn, event)

        mock_dlq.assert_called_once()

    def test_no_rows_returns_early(self) -> None:
        handler = self._handler()
        result = MagicMock()
        result.fetchall.return_value = []
        conn = MagicMock()
        conn.execute.return_value = result
        event = _make_event(
            "document.chunked",
            {"document_id": str(DOCUMENT_ID), "chunk_count": 0, "text_key": "text/doc.txt"},
        )
        handler.on_document_chunked(conn, event)
