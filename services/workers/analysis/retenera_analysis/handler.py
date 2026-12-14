"""Analysis event handler: extracts knowledge with inference outside DB transactions."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Connection, text

from retenera_analysis.extractor import (
    ExtractedConcept,
    canonical_concept_key,
    extract_with_llm,
)
from retenera_core.events import (
    DocumentEmbedded,
    DocumentKnowledgeExtracted,
    Event,
    make_event,
)
from retenera_core.llm import LLMGateway
from retenera_core.logging import get_logger
from retenera_core.outbox import enqueue

log = get_logger("retenera.analysis")


@dataclass(frozen=True)
class AnalysisChunk:
    id: UUID
    text: str


@dataclass(frozen=True)
class PreparedAnalysis:
    document_id: UUID
    user_id: UUID
    chunks: tuple[AnalysisChunk, ...]
    existing_concepts: dict[str, tuple[UUID, str]]


@dataclass(frozen=True)
class InferredAnalysis:
    prepared: PreparedAnalysis
    chunks: tuple[tuple[UUID, list[ExtractedConcept]], ...]


class AnalysisHandler:
    def __init__(
        self,
        gateway: LLMGateway | None = None,
        ml_base_url: str = "http://ml:8001",
    ) -> None:
        self.gateway = gateway
        self.ml_base_url = ml_base_url.rstrip("/")

    def prepare_document_embedded(self, conn: Connection, event: Event) -> PreparedAnalysis | None:
        """Read immutable source data in a short transaction."""
        payload = DocumentEmbedded.model_validate(event.payload)
        rows = conn.execute(
            text("select id, seq, text from chunks where document_id = :doc_id order by seq"),
            {"doc_id": payload.document_id},
        ).fetchall()
        if not rows:
            log.warning("no_chunks_for_analysis", document_id=str(payload.document_id))
            return None

        existing_concepts: dict[str, tuple[UUID, str]] = {}
        for existing in conn.execute(
            text("select id, name from concepts where user_id = :u"), {"u": event.user_id}
        ):
            key = canonical_concept_key(existing.name)
            if key:
                existing_concepts.setdefault(key, (existing.id, existing.name))

        chunks = tuple(AnalysisChunk(id=row.id, text=str(row.text)) for row in rows)
        return PreparedAnalysis(
            document_id=payload.document_id,
            user_id=event.user_id,
            chunks=chunks,
            existing_concepts=existing_concepts,
        )

    def infer_document_embedded(self, prepared: PreparedAnalysis | None) -> InferredAnalysis | None:
        """Call the configured LLM without holding a PostgreSQL connection."""
        if prepared is None:
            return None
        extracted_chunks: list[tuple[UUID, list[ExtractedConcept]]] = []
        for chunk in prepared.chunks:
            extracted = extract_with_llm(
                chunk.text,
                self.gateway,
                document_id=str(prepared.document_id),
                ml_base_url=self.ml_base_url,
            )
            extracted_chunks.append((chunk.id, extracted))
        return InferredAnalysis(prepared=prepared, chunks=tuple(extracted_chunks))

    def commit_document_embedded(
        self, conn: Connection, event: Event, inferred: InferredAnalysis | None
    ) -> None:
        """Persist concepts, questions, edges and the outbox event atomically."""
        if inferred is None:
            return
        prepared = inferred.prepared
        seen_concepts = dict(prepared.existing_concepts)
        question_count = 0
        document_concept_ids: set[UUID] = set()

        for chunk_id, extracted in inferred.chunks:
            for item in extracted:
                key = canonical_concept_key(item.name)
                if not key:
                    continue
                if key in seen_concepts:
                    cid, _ = seen_concepts[key]
                else:
                    cid = conn.execute(
                        text(
                            "insert into concepts "
                            "(user_id, name, summary, source_document_id, source_chunk_id) "
                            "values (:u, :name, :summary, :doc_id, :chunk_id) "
                            "on conflict (user_id, name) do update set summary = excluded.summary "
                            "returning id"
                        ),
                        {
                            "u": prepared.user_id,
                            "name": item.name,
                            "summary": item.summary,
                            "doc_id": prepared.document_id,
                            "chunk_id": chunk_id,
                        },
                    ).scalar_one()
                    seen_concepts[key] = (cid, item.name)
                document_concept_ids.add(cid)
                existing_q = conn.execute(
                    text(
                        "select 1 from questions "
                        "where user_id = :u and concept_id = :cid and chunk_id = :chunk_id"
                    ),
                    {"u": prepared.user_id, "cid": cid, "chunk_id": chunk_id},
                ).first()
                if existing_q is None:
                    conn.execute(
                        text(
                            "insert into questions "
                            "(user_id, concept_id, chunk_id, prompt, answer, difficulty, "
                            "grounded, grounding_detail) "
                            "values (:u, :cid, :chunk_id, :prompt, :answer, :diff, "
                            ":grounded, :detail)"
                        ),
                        {
                            "u": prepared.user_id,
                            "cid": cid,
                            "chunk_id": chunk_id,
                            "prompt": item.question_prompt,
                            "answer": item.question_answer,
                            "diff": item.difficulty,
                            "grounded": item.grounded,
                            "detail": item.grounding_detail,
                        },
                    )
                    question_count += 1

        unique_concepts = len(document_concept_ids)

        # Relationships are intentionally not inferred from concept ordering or
        # generic dependency cues. Add edges only when extraction returns an explicit,
        # source-grounded relation with its own evidence span.

        enqueue(
            conn,
            make_event(
                DocumentKnowledgeExtracted(
                    document_id=prepared.document_id,
                    concept_count=unique_concepts,
                    question_count=question_count,
                ),
                user_id=prepared.user_id,
            ),
        )
        log.info(
            "knowledge_extracted",
            document_id=str(prepared.document_id),
            concepts=unique_concepts,
            questions=question_count,
        )

    def on_document_embedded(self, conn: Connection, event: Event) -> None:
        """Compatibility entry point for direct unit tests; production uses PhasedHandler."""
        prepared = self.prepare_document_embedded(conn, event)
        inferred = self.infer_document_embedded(prepared)
        self.commit_document_embedded(conn, event, inferred)
