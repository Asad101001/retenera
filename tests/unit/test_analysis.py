"""Unit tests for Phase 4 deterministic and LLM-assisted concept extraction."""

from unittest.mock import MagicMock

from recall_analysis.extractor import extract_deterministic, extract_with_llm
from recall_core.llm import LLMResponse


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
    items = extract_with_llm("Some passage", gateway, document_id="doc-1")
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
