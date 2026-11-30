"""Analysis event handler: consumes document.embedded -> populates concepts & questions."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Connection, text

from recall_analysis.extractor import extract_with_llm
from recall_core.events import (
    DocumentEmbedded,
    DocumentKnowledgeExtracted,
    Event,
    make_event,
)
from recall_core.llm import LLMGateway
from recall_core.logging import get_logger
from recall_core.outbox import enqueue

log = get_logger("recall.analysis")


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

        concept_ids: list[UUID] = []
        question_count = 0

        for row in rows[:10]:
            extracted = extract_with_llm(
                row.text,
                self.gateway,
                document_id=str(payload.document_id),
            )
            for item in extracted:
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
                concept_ids.append(cid)
                conn.execute(
                    text(
                        "insert into questions "
                        "(user_id, concept_id, chunk_id, prompt, answer, difficulty) "
                        "values (:u, :cid, :chunk_id, :prompt, :answer, :diff)"
                    ),
                    {
                        "u": event.user_id,
                        "cid": cid,
                        "chunk_id": row.id,
                        "prompt": item.question_prompt,
                        "answer": item.question_answer,
                        "diff": item.difficulty,
                    },
                )
                question_count += 1

        # Link consecutive concepts from the same document with 'related' edges
        for prev_id, next_id in zip(concept_ids, concept_ids[1:], strict=False):
            if prev_id == next_id:
                continue
            conn.execute(
                text(
                    "insert into concept_edges "
                    "(user_id, from_concept_id, to_concept_id, relation) "
                    "values (:u, :a, :b, 'related') "
                    "on conflict (from_concept_id, to_concept_id, relation) do nothing"
                ),
                {"u": event.user_id, "a": prev_id, "b": next_id},
            )

        enqueue(
            conn,
            make_event(
                DocumentKnowledgeExtracted(
                    document_id=payload.document_id,
                    concept_count=len(set(concept_ids)),
                    question_count=question_count,
                ),
                user_id=event.user_id,
            ),
        )
        log.info(
            "knowledge_extracted",
            document_id=str(payload.document_id),
            concepts=len(set(concept_ids)),
            questions=question_count,
        )
