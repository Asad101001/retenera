"""Ingest event handler: UPLOADED -> EXTRACTED -> CHUNKED -> EMBEDDED / DLQ."""

from __future__ import annotations

import time
from uuid import UUID

import httpx
from pydantic import BaseModel, ValidationError
from redis import Redis
from sqlalchemy import Connection, text

from retenera_core.blobstore import BlobStore
from retenera_core.events import (
    DocumentChunked,
    DocumentEmbedded,
    DocumentExtracted,
    DocumentFailed,
    DocumentUploaded,
    Event,
    make_event,
)
from retenera_core.logging import get_logger
from retenera_core.outbox import enqueue
from retenera_core.retry import RetryExhausted, retry_with_backoff
from retenera_core.streams import DeadLetter
from retenera_ingest.chunking import chunk_pages
from retenera_ingest.extract import ExtractionError, extract_pdf

log = get_logger("retenera.ingest")

_ML_MAX_ATTEMPTS = 5
_ML_BASE_DELAY = 2.0
_ML_MAX_DELAY = 30.0


class _EmbedPayload(BaseModel):
    embeddings: list[list[float]]


class IngestHandler:
    def __init__(
        self,
        blobstore: BlobStore,
        ml_base_url: str = "http://localhost:8001",
        artificial_delay_seconds: float = 0.0,
        redis: Redis[str] | None = None,
    ) -> None:
        self.blobstore = blobstore
        self.ml_base_url = ml_base_url.rstrip("/")
        self.artificial_delay_seconds = artificial_delay_seconds
        self._redis = redis

    def on_document_uploaded(self, conn: Connection, event: Event) -> None:
        """Extract raw text from the uploaded PDF."""
        payload = DocumentUploaded.model_validate(event.payload)
        row = conn.execute(
            text("select status, object_key, dlq_event_type from documents where id = :id"),
            {"id": payload.document_id},
        ).one_or_none()
        if row is None:
            log.warning("document_missing", document_id=str(payload.document_id))
            return
        if row.status != "UPLOADED" and not (
            row.status == "DLQ" and row.dlq_event_type == "document.uploaded"
        ):
            log.info("document_already_advanced", document_id=str(payload.document_id))
            return
        data = self.blobstore.get(row.object_key)
        if self.artificial_delay_seconds > 0:
            time.sleep(self.artificial_delay_seconds)
        try:
            pages = extract_pdf(data)
        except ExtractionError as exc:
            self._fail(
                conn,
                event,
                payload.document_id,
                str(exc),
                stage="extract",
                expected_status="UPLOADED",
                expected_dlq_event_type="document.uploaded",
            )
            return
        text_key = f"text/{payload.document_id}.txt"
        body = "\f".join(pages)
        self.blobstore.put(text_key, body.encode("utf-8"), "text/plain; charset=utf-8")
        updated = conn.execute(
            text(
                "update documents set status = 'EXTRACTED', dlq_event_type = null, "
                "page_count = :pages, char_count = :chars, text_key = :text_key, "
                "updated_at = now() where id = :id and (status = 'UPLOADED' or "
                "(status = 'DLQ' and dlq_event_type = 'document.uploaded'))"
            ),
            {
                "pages": len(pages),
                "chars": len(body),
                "text_key": text_key,
                "id": payload.document_id,
            },
        ).rowcount
        if updated:
            enqueue(
                conn,
                make_event(
                    DocumentExtracted(
                        document_id=payload.document_id,
                        page_count=len(pages),
                        char_count=len(body),
                        text_key=text_key,
                    ),
                    user_id=event.user_id,
                ),
            )

    def on_document_extracted(self, conn: Connection, event: Event) -> None:
        """Chunk the extracted text with page-exact boundaries and store chunks."""
        payload = DocumentExtracted.model_validate(event.payload)
        row = conn.execute(
            text("select status, text_key, dlq_event_type from documents where id = :id"),
            {"id": payload.document_id},
        ).one_or_none()
        if row is None:
            log.warning("document_missing", document_id=str(payload.document_id))
            return
        if row.status != "EXTRACTED" and not (
            row.status == "DLQ" and row.dlq_event_type == "document.extracted"
        ):
            log.info("document_skip_chunk", status=row.status, document_id=str(payload.document_id))
            return
        raw = self.blobstore.get(row.text_key).decode("utf-8")
        pages = raw.split("\f")
        chunks = chunk_pages(pages)
        if not chunks:
            self._fail(
                conn,
                event,
                payload.document_id,
                "no chunks produced",
                stage="chunk",
                expected_status="EXTRACTED",
                expected_dlq_event_type="document.extracted",
            )
            return

        for chunk in chunks:
            conn.execute(
                text(
                    "insert into chunks (document_id, seq, page_num, char_start, char_end, text) "
                    "values (:doc_id, :seq, :page_num, :char_start, :char_end, :text) "
                    "on conflict (document_id, seq) do nothing"
                ),
                {
                    "doc_id": payload.document_id,
                    "seq": chunk.seq,
                    "page_num": chunk.page_num,
                    "char_start": chunk.char_start,
                    "char_end": chunk.char_end,
                    "text": chunk.text,
                },
            )

        updated = conn.execute(
            text(
                "update documents set status = 'CHUNKED', dlq_event_type = null, "
                "updated_at = now() where id = :id and (status = 'EXTRACTED' or "
                "(status = 'DLQ' and dlq_event_type = 'document.extracted'))"
            ),
            {"id": payload.document_id},
        ).rowcount
        if updated:
            enqueue(
                conn,
                make_event(
                    DocumentChunked(
                        document_id=payload.document_id,
                        chunk_count=len(chunks),
                        text_key=payload.text_key,
                    ),
                    user_id=event.user_id,
                ),
            )

    def prepare_chunked(
        self, conn: Connection, event: Event
    ) -> tuple[DocumentChunked, list[tuple[UUID, str]]] | None:
        """Short TX 1: load chunks eligible for embedding before calling ML service."""
        payload = DocumentChunked.model_validate(event.payload)
        doc = conn.execute(
            text("select status, dlq_event_type from documents where id = :id"),
            {"id": payload.document_id},
        ).one_or_none()
        if doc is None or not (
            doc.status == "CHUNKED"
            or (doc.status == "DLQ" and doc.dlq_event_type == "document.chunked")
        ):
            return None
        rows = conn.execute(
            text("select id, seq, text from chunks where document_id = :doc_id order by seq"),
            {"doc_id": payload.document_id},
        ).fetchall()
        if not rows:
            log.warning("no_chunks_for_embedding", document_id=str(payload.document_id))
            return None
        return payload, [(r.id, str(r.text)) for r in rows]

    def infer_chunked(
        self, prepared: tuple[DocumentChunked, list[tuple[UUID, str]]] | None
    ) -> tuple[DocumentChunked, list[tuple[UUID, str]], list[list[float]]] | None:
        """External HTTP step (NO DB transaction open): embed all chunks via ML service."""
        if prepared is None:
            return None
        payload, items = prepared
        texts = [t for _, t in items]
        try:
            embeddings = retry_with_backoff(
                self._call_embed,
                texts,
                max_attempts=_ML_MAX_ATTEMPTS,
                base_delay=_ML_BASE_DELAY,
                max_delay=_ML_MAX_DELAY,
                retryable=(httpx.HTTPError, OSError, RuntimeError, ValueError, ValidationError),
            )
        except RetryExhausted as exc:
            raise DeadLetter(str(exc), attempts=_ML_MAX_ATTEMPTS) from exc
        if len(embeddings) != len(items):
            raise DeadLetter("embedding count mismatch", attempts=1)
        return payload, items, embeddings

    def commit_chunked(
        self,
        conn: Connection,
        event: Event,
        inferred: tuple[DocumentChunked, list[tuple[UUID, str]], list[list[float]]] | None,
    ) -> None:
        """Short TX 2: write vectors and advance document to EMBEDDED."""
        if inferred is None:
            return
        payload, items, embeddings = inferred
        updated = conn.execute(
            text(
                "update documents set status = 'EMBEDDED', dlq_event_type = null, "
                "error = null, updated_at = now() where id = :id and "
                "(status = 'CHUNKED' or "
                "(status = 'DLQ' and dlq_event_type = 'document.chunked'))"
            ),
            {"id": payload.document_id},
        ).rowcount
        if not updated:
            return

        for (chunk_id, _), vec in zip(items, embeddings, strict=True):
            conn.execute(
                text("update chunks set embedding = cast(:vec as vector) where id = :id"),
                {"vec": self._pg_vector(vec), "id": chunk_id},
            )

        enqueue(
            conn,
            make_event(
                DocumentEmbedded(
                    document_id=payload.document_id,
                    chunk_count=len(items),
                ),
                user_id=event.user_id,
            ),
        )

    def on_document_chunked(self, conn: Connection, event: Event) -> None:
        """Direct single-connection entry point (used in unit/mock tests)."""
        prep = self.prepare_chunked(conn, event)
        inferred = self.infer_chunked(prep)
        self.commit_chunked(conn, event, inferred)

    def _call_embed(self, texts: list[str]) -> list[list[float]]:
        """POST /embed to ML service, returning validated embeddings list."""
        with httpx.Client(base_url=self.ml_base_url, timeout=60.0) as client:
            resp = client.post("/embed", json={"texts": texts})
            resp.raise_for_status()
            parsed = _EmbedPayload.model_validate(resp.json())
            if len(parsed.embeddings) != len(texts):
                raise ValueError(f"expected {len(texts)} embeddings, got {len(parsed.embeddings)}")
            return parsed.embeddings

    @staticmethod
    def _pg_vector(vec: list[float]) -> str:
        """Convert a float list to Postgres vector literal string."""
        return "[" + ",".join(f"{v:.8f}" for v in vec) + "]"

    def _fail(
        self,
        conn: Connection,
        event: Event,
        document_id: UUID,
        error: str,
        stage: str,
        expected_status: str,
        expected_dlq_event_type: str,
    ) -> None:
        updated = conn.execute(
            text(
                "update documents set status = 'FAILED', dlq_event_type = null, "
                "error = :error, attempts = attempts + 1, updated_at = now() "
                "where id = :id and (status = :expected_status or "
                "(status = 'DLQ' and dlq_event_type = :expected_dlq_event_type))"
            ),
            {
                "error": error,
                "id": document_id,
                "expected_status": expected_status,
                "expected_dlq_event_type": expected_dlq_event_type,
            },
        ).rowcount
        if updated:
            enqueue(
                conn,
                make_event(
                    DocumentFailed(document_id=document_id, stage=stage, error=error),
                    user_id=event.user_id,
                ),
            )
        log.warning("document_failed", document_id=str(document_id), stage=stage, error=error)

    def on_dead_letter(self, conn: Connection, event: Event, error: str) -> None:
        raw_id = event.payload.get("document_id")
        if raw_id is None:
            return
        try:
            document_id = UUID(str(raw_id))
        except (TypeError, ValueError):
            log.warning("dead_letter_invalid_document_id", event_type=event.type)
            return

        expected_status = {
            "document.uploaded": "UPLOADED",
            "document.extracted": "EXTRACTED",
            "document.chunked": "CHUNKED",
        }.get(event.type)
        if expected_status is None:
            return

        conn.execute(
            text(
                "update documents set status = 'DLQ', dlq_event_type = :event_type, "
                "error = :error, updated_at = now() where id = :id and ("
                "status = :expected_status or "
                "(status = 'DLQ' and dlq_event_type = :event_type))"
            ),
            {
                "event_type": event.type,
                "expected_status": expected_status,
                "error": f"dead-lettered: {error}"[:500],
                "id": document_id,
            },
        )
