"""Sentence-aware text chunking with configurable token-budget and overlap.

Strategy
--------
1. Split each page on paragraph boundaries (blank lines).
2. If any paragraph exceeds *max_words*, split it on sentence boundaries
   (or fixed word windows if a single sentence is still too long).
3. Accumulate segments until the word budget is reached.
4. When a chunk overflows, emit it and start a new one seeded with the
   last *overlap_words* words from the previous chunk.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(slots=True)
class Chunk:
    seq: int
    page_num: int  # 1-based
    char_start: int  # offset inside full document text (pages joined by \f)
    char_end: int
    text: str


def _word_count(text: str) -> int:
    return len(text.split())


def _split_oversized(text: str, max_words: int, base_offset: int) -> list[tuple[str, int]]:
    """Split a paragraph larger than *max_words* into smaller (segment, offset) pieces."""
    if _word_count(text) <= max_words:
        return [(text, base_offset)]

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    if len(sentences) <= 1:
        words = text.split()
        pieces: list[tuple[str, int]] = []
        step = max(1, max_words)
        offset = base_offset
        for i in range(0, len(words), step):
            seg = " ".join(words[i : i + step])
            pieces.append((seg, offset))
            offset += len(seg) + 1
        return pieces

    pieces = []
    buf: list[str] = []
    buf_words = 0
    offset = base_offset
    for sent in sentences:
        sw = _word_count(sent)
        if sw > max_words:
            if buf:
                seg = " ".join(buf)
                pieces.append((seg, offset))
                offset += len(seg) + 1
                buf, buf_words = [], 0
            pieces.extend(_split_oversized(sent, max_words, offset))
            offset += len(sent) + 1
            continue
        if buf_words + sw > max_words and buf:
            seg = " ".join(buf)
            pieces.append((seg, offset))
            offset += len(seg) + 1
            buf, buf_words = [], 0
        buf.append(sent)
        buf_words += sw
    if buf:
        pieces.append((" ".join(buf), offset))
    return pieces


def chunk_pages(
    pages: list[str],
    max_words: int = 400,
    overlap_words: int = 50,
) -> list[Chunk]:
    """Split a list of page strings into overlapping :class:`Chunk` objects."""
    if not pages:
        return []

    paragraphs: list[tuple[int, str, int]] = []
    doc_offset = 0
    for page_idx, page_text in enumerate(pages):
        page_num = page_idx + 1
        for para in re.split(r"\n{2,}", page_text):
            para = para.strip()
            if not para:
                doc_offset += 1
                continue
            for seg, seg_offset in _split_oversized(para, max_words, doc_offset):
                paragraphs.append((page_num, seg, seg_offset))
            doc_offset += len(para) + 1
        doc_offset += 1

    if not paragraphs:
        return []

    chunks: list[Chunk] = []
    seq = 0
    current_paras: list[tuple[int, str, int]] = []
    current_words = 0
    seed_tail = ""

    def _emit() -> None:
        nonlocal seq, seed_tail
        if not current_paras:
            return
        text = " ".join(p for _, p, _ in current_paras).strip()
        if not text:
            return
        page_num = current_paras[0][0]
        char_start = current_paras[0][2]
        char_end = current_paras[-1][2] + len(current_paras[-1][1])
        chunks.append(
            Chunk(
                seq=seq,
                page_num=page_num,
                char_start=char_start,
                char_end=char_end,
                text=text,
            )
        )
        seq += 1
        words = text.split()
        seed_tail = " ".join(words[-overlap_words:]) if len(words) > overlap_words else text

    for page_num, para, char_start in paragraphs:
        para_words = _word_count(para)
        if current_words + para_words > max_words and current_paras:
            _emit()
            current_paras = []
            current_words = 0
            if seed_tail:
                current_paras.append((page_num, seed_tail, char_start))
                current_words = _word_count(seed_tail)
        current_paras.append((page_num, para, char_start))
        current_words += para_words

    _emit()
    return chunks
