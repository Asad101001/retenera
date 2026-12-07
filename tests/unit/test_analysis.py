"""Unit tests for Phase 4 deterministic and LLM-assisted concept extraction."""

import json
from unittest.mock import MagicMock

import pytest

from recall_analysis.extractor import extract_deterministic, extract_with_llm
from recall_core.llm import LLMResponse, LLMUnavailableError


def test_extract_deterministic_produces_concepts_and_questions() -> None:
    text = (
        "The transactional outbox pattern ensures reliable event publishing in Postgres. "
        "Redis Streams consumer groups coordinate distributed worker delivery."
    )
    concepts = extract_deterministic(text, max_concepts=3)
    assert len(concepts) == 2
    assert all(c.question_prompt and c.question_answer for c in concepts)


def test_extract_with_llm_parses_json_response() -> None:
    gateway = MagicMock()
    gateway.providers = [MagicMock()]
    gateway.generate.return_value = LLMResponse(
        provider="groq",
        model="llama",
        content=(
            '[{"name": "Outbox Pattern", "summary": "ACID event storage", '
            '"question_prompt": "Why use an outbox?", '
            '"question_answer": "To avoid dual writes.", "difficulty": 2}]'
        ),
    )
    items = extract_with_llm(
        "The Outbox Pattern provides ACID event storage to avoid dual writes.",
        gateway,
        document_id="doc-1",
    )
    assert len(items) == 1
    assert items[0].name == "Outbox Pattern"
    assert items[0].difficulty == 2


def _gateway(content: str) -> MagicMock:
    gateway = MagicMock()
    gateway.providers = [MagicMock()]
    gateway.generate.return_value = LLMResponse(provider="groq", model="m", content=content)
    return gateway


_PASSAGE = (
    "Selective Repeat retransmits only lost packets. Pipelining lets the sender transmit many "
    "segments before an ACK. SNMP runs over UDP."
)


def test_invalid_llm_json_yields_no_concepts_instead_of_junk_fallback() -> None:
    assert extract_with_llm(_PASSAGE, _gateway("not valid json at all")) == []


def test_llm_with_no_valid_items_yields_no_concepts_instead_of_junk_fallback() -> None:
    assert extract_with_llm(_PASSAGE, _gateway("[]")) == []
    bad = json.dumps(
        [{"name": "Lost", "question_prompt": "What is lost?", "question_answer": "Packets."}]
    )
    assert extract_with_llm(_PASSAGE, _gateway(bad)) == []


def test_llm_json_wrapped_in_prose_or_object_is_parsed() -> None:
    item = {
        "name": "Pipelining",
        "summary": "Send many segments before an ACK.",
        "question_prompt": "What does Pipelining let the sender do?",
        "question_answer": "Transmit many segments before an ACK.",
    }
    wrapped = f"Here you go: {json.dumps([item])} Done."
    assert [c.name for c in extract_with_llm(_PASSAGE, _gateway(wrapped))] == ["Pipelining"]
    obj = json.dumps({"concepts": [item]})
    assert [c.name for c in extract_with_llm(_PASSAGE, _gateway(obj))] == ["Pipelining"]


def test_llm_items_with_ungrounded_question_or_answer_are_rejected() -> None:
    off_topic = {
        "name": "Selective Repeat",
        "summary": "s",
        "question_prompt": "What colour is the sky on Mars?",
        "question_answer": "Butterscotch dunes orbit quietly.",
    }
    generic = {
        "name": "SNMP",
        "summary": "s",
        "question_prompt": "Explain how SNMP works.",
        "question_answer": "SNMP runs over UDP.",
    }
    assert extract_with_llm(_PASSAGE, _gateway(json.dumps([off_topic, generic]))) == []


def test_name_grounding_matches_whole_words_not_substrings() -> None:
    item = {
        "name": "Pipe",
        "summary": "s",
        "question_prompt": "What does Pipelining let the sender do?",
        "question_answer": "Transmit many segments before an ACK.",
    }
    assert extract_with_llm(_PASSAGE, _gateway(json.dumps([item]))) == []


def test_deterministic_fallback_does_not_invent_concepts_or_generic_questions() -> None:
    text = (
        "The packet was lost and then the sender decided to resend it again quickly. "
        "Different paths give different delays."
    )
    assert extract_deterministic(text) == []


def test_deterministic_questions_are_cloze_prompts_from_the_source() -> None:
    text = "Lost packets are not retransmitted by UDP. Resend is handled by the application."
    items = extract_deterministic(text)
    assert [c.name for c in items] == ["UDP"]
    assert "_____" in items[0].question_prompt
    assert items[0].question_answer == "UDP"


def test_extract_with_llm_propagates_llm_unavailable() -> None:
    gateway = MagicMock()
    gateway.providers = [MagicMock()]
    gateway.generate.side_effect = LLMUnavailableError("groq rate limited")
    with pytest.raises(LLMUnavailableError):
        extract_with_llm("UDP uses a 16-bit checksum.", gateway, document_id="doc-1")


def test_extract_with_llm_filters_junk_and_duplicates() -> None:
    gateway = MagicMock()
    gateway.providers = [MagicMock()]
    gateway.generate.return_value = LLMResponse(
        provider="groq",
        model="openai/gpt-oss-20b",
        content=json.dumps(
            [
                {
                    "name": "Lost",
                    "summary": "Lost packet",
                    "question_prompt": "Explain how Lost works based on the source material.",
                    "question_answer": "Lost.",
                    "difficulty": 1,
                },
                {
                    "name": "Selective Repeat",
                    "summary": "Receivers buffer out-of-order packets.",
                    "question_prompt": ("How does Selective Repeat handle out-of-order packets?"),
                    "question_answer": "It buffers them and ACKs individually.",
                    "difficulty": 3,
                },
                {
                    "name": "selective repeat",
                    "summary": "Duplicate",
                    "question_prompt": "What is selective repeat?",
                    "question_answer": "ARQ protocol.",
                    "difficulty": 3,
                },
            ]
        ),
    )
    passage = (
        "Lost packets trigger timers. Selective Repeat allows the receiver to buffer "
        "out-of-order packets and acknowledge each correctly received packet individually."
    )
    items = extract_with_llm(passage, gateway, document_id="doc-2")
    assert len(items) == 1
    assert items[0].name == "Selective Repeat"
