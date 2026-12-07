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


def test_extract_with_llm_falls_back_on_invalid_json() -> None:
    gateway = MagicMock()
    gateway.providers = [MagicMock()]
    gateway.generate.return_value = LLMResponse(
        provider="groq",
        model="llama",
        content="not valid json at all",
    )
    text = "HNSW indexes speed up approximate nearest neighbor search in pgvector."
    items = extract_with_llm(text, gateway)
    assert len(items) == 1
    assert items[0].question_answer == text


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
