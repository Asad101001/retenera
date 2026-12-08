from uuid import uuid4

import pytest

from retenera_core.events import (
    DocumentUploaded,
    Event,
    UnknownEventType,
    make_event,
    stream_for,
)
from retenera_core.logging import correlation_context


def _uploaded() -> DocumentUploaded:
    return DocumentUploaded(
        document_id=uuid4(), object_key="raw/x.pdf", filename="x.pdf", content_hash="abc"
    )


def test_event_roundtrip() -> None:
    event = make_event(_uploaded(), user_id=uuid4())
    restored = Event.model_validate_json(event.model_dump_json())
    assert restored == event
    assert restored.type == "document.uploaded"


def test_payload_is_parsed_into_typed_model() -> None:
    payload = _uploaded()
    event = make_event(payload, user_id=uuid4())
    assert event.parse_payload() == payload


def test_unknown_event_type_is_rejected() -> None:
    event = Event(type="nope.nothing", correlation_id="c", user_id=uuid4(), payload={})
    with pytest.raises(UnknownEventType):
        event.parse_payload()


def test_stream_is_derived_from_aggregate() -> None:
    assert stream_for("document.uploaded") == "events.document"
    assert stream_for("action.proposed") == "events.action"


def test_correlation_id_is_taken_from_context() -> None:
    with correlation_context("abc123"):
        event = make_event(_uploaded(), user_id=uuid4())
    assert event.correlation_id == "abc123"


def test_each_event_gets_a_fresh_id() -> None:
    payload = _uploaded()
    user = uuid4()
    assert make_event(payload, user_id=user).id != make_event(payload, user_id=user).id
