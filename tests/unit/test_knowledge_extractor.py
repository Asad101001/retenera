"""Unit tests for the upgraded deterministic concept/prerequisite extractor."""

from recall_analysis.extractor import extract_deterministic, has_prerequisite_cue


def test_extracts_definition_concept_name() -> None:
    text = (
        "Transactional Outbox is a database pattern that guarantees at-least-once event delivery "
        "without two-phase commit."
    )
    items = extract_deterministic(text, max_concepts=3)
    assert len(items) == 1
    assert items[0].name == "Transactional Outbox"
    assert "Define Transactional Outbox" in items[0].question_prompt


def test_avoids_stopword_only_junk_names() -> None:
    text = (
        "These components communicate through Redis Streams consumer groups for reliable "
        "processing across distributed workers."
    )
    items = extract_deterministic(text, max_concepts=3)
    assert len(items) == 1
    assert not items[0].name.lower().startswith("these ")
    assert not items[0].name.lower().startswith("through ")


def test_detects_prerequisite_cues() -> None:
    assert has_prerequisite_cue("Breadth-First Search requires a Queue data structure.") is True
    assert has_prerequisite_cue("Python lists support slicing.") is False
