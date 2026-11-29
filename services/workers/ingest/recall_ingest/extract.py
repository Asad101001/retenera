import pymupdf


class ExtractionError(Exception):
    pass


def extract_pdf(data: bytes) -> list[str]:
    try:
        document = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise ExtractionError("unreadable pdf") from exc
    with document:
        if document.needs_pass:
            raise ExtractionError("encrypted pdf")
        pages = [page.get_text("text") for page in document]
    if not pages:
        raise ExtractionError("pdf has no pages")
    if not any(page.strip() for page in pages):
        raise ExtractionError("no extractable text (scanned pdf? OCR is not enabled)")
    return pages
