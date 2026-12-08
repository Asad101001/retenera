"""Analysis event handler: consumes document.embedded -> populates concepts & questions."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Connection, text

from retenera_analysis.extractor import (
    canonical_concept_key,
    extract_with_llm,
    has_prerequisite_cue,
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


class AnalysisHandler:
    def __init__(self, gateway: LLMGateway | None = None) -> None:
        self.gateway = gateway

    def on_document_embedded(self, conn: Connection, event: Event) -> None:
        payload = DocumentEmbedded.model_validate(event.payload)
        rows = conn.execute(
            text("select id, seq, text from chunks where document_id = :doc_id order by seq"),
            {"doc_id": payload.document_id},
        ).fetchall()
        if not rows:
            log.warning("no_chunks_for_analysis", document_id=str(payload.document_id))
            return

        concept_chunks: list[tuple[UUID, UUID, bool]] = []
        seen_concepts: dict[str, tuple[UUID, str]] = {}
        for existing in conn.execute(
            text("select id, name from concepts where user_id = :u"), {"u": event.user_id}
        ):
            existing_key = canonical_concept_key(existing.name)
            if existing_key:
                seen_concepts.setdefault(existing_key, (existing.id, existing.name))
        question_count = 0

        for row in rows:
            extracted = extract_with_llm(
                row.text,
                self.gateway,
                document_id=str(payload.document_id),
            )
            prereq_cue = has_prerequisite_cue(row.text)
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
                            "u": event.user_id,
                            "name": item.name,
                            "summary": item.summary,
                            "doc_id": payload.document_id,
                            "chunk_id": row.id,
                        },
                    ).scalar_one()
                    seen_concepts[key] = (cid, item.name)
                concept_chunks.append((cid, row.id, prereq_cue))
                existing_q = conn.execute(
                    text(
                        "select 1 from questions "
                        "where user_id = :u and concept_id = :cid and chunk_id = :chunk_id"
                    ),
                    {"u": event.user_id, "cid": cid, "chunk_id": row.id},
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
                            "u": event.user_id,
                            "cid": cid,
                            "chunk_id": row.id,
                            "prompt": item.question_prompt,
                            "answer": item.question_answer,
                            "diff": item.difficulty,
                            "grounded": item.grounded,
                            "detail": item.grounding_detail,
                        },
                    )
                    question_count += 1

        # Link consecutive concepts with evidence chunk and confidence.
        for (prev_id, chunk_id, _), (next_id, _, next_prereq) in zip(
            concept_chunks, concept_chunks[1:], strict=False
        ):
            if prev_id == next_id:
                continue
            relation = "prerequisite" if next_prereq else "related"
            confidence = 0.75 if next_prereq else 0.55
            conn.execute(
                text(
                    "insert into concept_edges "
                    "(user_id, from_concept_id, to_concept_id, relation, "
                    "evidence_chunk_id, confidence) "
                    "values (:u, :a, :b, :rel, :chunk_id, :conf) "
                    "on conflict (from_concept_id, to_concept_id, relation) do nothing"
                ),
                {
                    "u": event.user_id,
                    "a": prev_id,
                    "b": next_id,
                    "rel": relation,
                    "chunk_id": chunk_id,
                    "conf": confidence,
                },
            )

        unique_concepts = len({cid for cid, _, _ in concept_chunks})
        enqueue(
            conn,
            make_event(
                DocumentKnowledgeExtracted(
                    document_id=payload.document_id,
                    concept_count=unique_concepts,
                    question_count=question_count,
                ),
                user_id=event.user_id,
            ),
        )
        log.info(
            "knowledge_extracted",
            document_id=str(payload.document_id),
            concepts=unique_concepts,
            questions=question_count,
        )
