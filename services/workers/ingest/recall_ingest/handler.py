import time

from sqlalchemy import Connection, text

from recall_core.blobstore import BlobStore
from recall_core.events import (
    DocumentExtracted,
    DocumentFailed,
    DocumentUploaded,
    Event,
    make_event,
)
from recall_core.logging import get_logger
from recall_core.outbox import enqueue
from recall_ingest.extract import ExtractionError, extract_pdf

log = get_logger("recall.ingest")


class IngestHandler:
    def __init__(self, blobstore: BlobStore, artificial_delay_seconds: float = 0.0) -> None:
        self.blobstore = blobstore
        self.artificial_delay_seconds = artificial_delay_seconds

    def on_document_uploaded(self, conn: Connection, event: Event) -> None:
        payload = DocumentUploaded.model_validate(event.payload)
        row = conn.execute(
            text("select status, object_key from documents where id = :id"),
            {"id": payload.document_id},
        ).one_or_none()
        if row is None:
            log.warning("document_missing", document_id=str(payload.document_id))
            return
        if row.status != "UPLOADED":
            log.info("document_already_advanced", document_id=str(payload.document_id))
            return
        data = self.blobstore.get(row.object_key)
        if self.artificial_delay_seconds > 0:
            time.sleep(self.artificial_delay_seconds)
        try:
            pages = extract_pdf(data)
        except ExtractionError as exc:
            self._fail(conn, event, payload, str(exc))
            return
        text_key = f"text/{payload.document_id}.txt"
        body = "\f".join(pages)
        self.blobstore.put(text_key, body.encode("utf-8"), "text/plain; charset=utf-8")
        updated = conn.execute(
            text(
                "update documents set status = 'EXTRACTED', page_count = :pages, "
                "char_count = :chars, text_key = :text_key, updated_at = now() "
                "where id = :id and status = 'UPLOADED'"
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

    def _fail(
        self, conn: Connection, event: Event, payload: DocumentUploaded, error: str
    ) -> None:
        updated = conn.execute(
            text(
                "update documents set status = 'FAILED', error = :error, "
                "attempts = attempts + 1, updated_at = now() "
                "where id = :id and status = 'UPLOADED'"
            ),
            {"error": error, "id": payload.document_id},
        ).rowcount
        if updated:
            enqueue(
                conn,
                make_event(
                    DocumentFailed(document_id=payload.document_id, stage="extract", error=error),
                    user_id=event.user_id,
                ),
            )
        log.warning("document_failed", document_id=str(payload.document_id), error=error)
