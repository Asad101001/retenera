"""Unit tests for the upgraded deterministic concept/prerequisite extractor."""

from retenera_analysis.extractor import (
    canonical_concept_key,
    extract_deterministic,
    has_prerequisite_cue,
    is_valid_concept_name,
)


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


def test_rejects_verbs_participles_and_common_words() -> None:
    for bad in ("Lost", "Resend", "ACKed", "Different", "All", "Gives"):
        assert is_valid_concept_name(bad) is False
    for good in (
        "UDP",
        "TCP",
        "Ports",
        "SNMP",
        "Pipelining",
        "Multiplexing",
        "Datagram",
        "Checksum",
        "Selective Repeat",
    ):
        assert is_valid_concept_name(good) is True
    assert is_valid_concept_name("Sharding", trusted=True) is True
    assert is_valid_concept_name("Sending") is False


def test_canonical_concept_key_deduplicates_variants() -> None:
    assert canonical_concept_key("UDP") == canonical_concept_key("udp")
    assert canonical_concept_key("Datagrams") == canonical_concept_key("Datagram")
    assert canonical_concept_key("UDP") != canonical_concept_key("TCP")
