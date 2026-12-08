import pytest

from retenera_ingest.extract import ExtractionError, extract_pdf


def test_extracts_text_per_page(lecture_pdf: bytes) -> None:
    pages = extract_pdf(lecture_pdf)
    assert len(pages) == 3
    assert "Distributed Systems" in pages[0]
    assert "outbox" in pages[2]


def test_pdf_without_text_is_rejected(no_text_pdf: bytes) -> None:
    with pytest.raises(ExtractionError, match="no extractable text"):
        extract_pdf(no_text_pdf)


def test_garbage_is_rejected() -> None:
    with pytest.raises(ExtractionError):
        extract_pdf(b"%PDF-1.7 this is not really a pdf")


def test_trailing_bytes_do_not_break_extraction(lecture_pdf: bytes) -> None:
    assert len(extract_pdf(lecture_pdf + b"\n% unique-suffix-123\n")) == 3
