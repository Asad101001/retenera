from datetime import UTC, datetime
from typing import Any, ClassVar
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from retenera_core.logging import get_correlation_id, new_correlation_id


class UnknownEventType(Exception):
    pass


class EventPayload(BaseModel):
    event_type: ClassVar[str]


_REGISTRY: dict[str, type[EventPayload]] = {}


def register[T: EventPayload](cls: type[T]) -> type[T]:
    _REGISTRY[cls.event_type] = cls
    return cls


class Event(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    type: str
    version: int = 1
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    correlation_id: str
    traceparent: str | None = None
    user_id: UUID
    payload: dict[str, Any]

    def parse_payload(self) -> EventPayload:
        cls = _REGISTRY.get(self.type)
        if cls is None:
            raise UnknownEventType(self.type)
        return cls.model_validate(self.payload)


@register
class DocumentUploaded(EventPayload):
    event_type: ClassVar[str] = "document.uploaded"
    document_id: UUID
    object_key: str
    filename: str
    content_hash: str


@register
class DocumentExtracted(EventPayload):
    event_type: ClassVar[str] = "document.extracted"
    document_id: UUID
    page_count: int
    char_count: int
    text_key: str


@register
class DocumentFailed(EventPayload):
    event_type: ClassVar[str] = "document.failed"
    document_id: UUID
    stage: str
    error: str


@register
class DocumentChunked(EventPayload):
    event_type: ClassVar[str] = "document.chunked"
    document_id: UUID
    chunk_count: int
    text_key: str


@register
class DocumentEmbedded(EventPayload):
    event_type: ClassVar[str] = "document.embedded"
    document_id: UUID
    chunk_count: int


@register
class DocumentKnowledgeExtracted(EventPayload):
    event_type: ClassVar[str] = "document.knowledge_extracted"
    document_id: UUID
    concept_count: int
    question_count: int


@register
class AttemptSubmitted(EventPayload):
    event_type: ClassVar[str] = "attempt.submitted"
    attempt_id: UUID
    question_id: UUID
    concept_id: UUID
    grade: int
    session_id: UUID | None = None
    answered_at: datetime | None = None


@register
class MasteryUpdated(EventPayload):
    event_type: ClassVar[str] = "mastery.updated"
    concept_id: UUID
    question_id: UUID
    mastery: float
    next_due_at: datetime | None = None


@register
class ReminderDue(EventPayload):
    event_type: ClassVar[str] = "reminder.due"
    reminder_id: UUID
    due_count: int
    new_count: int


def make_event(payload: EventPayload, *, user_id: UUID, correlation_id: str | None = None) -> Event:
    return Event(
        type=payload.event_type,
        correlation_id=correlation_id or get_correlation_id() or new_correlation_id(),
        user_id=user_id,
        payload=payload.model_dump(mode="json"),
    )


def stream_for(event_type: str) -> str:
    return f"events.{event_type.split('.', 1)[0]}"
