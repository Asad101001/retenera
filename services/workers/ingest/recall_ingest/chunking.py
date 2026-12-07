"""Page-aware sentence chunking with exact document char offsets and word budgets.

Guarantees
----------
- Chunks never cross page boundaries so ``page_num`` is always exact.
- ``char_start`` and ``char_end`` are exact character offsets in ``"\f".join(pages)``.
- Overlap is bounded so total words in each chunk stay within ``max_words``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(slots=True)
class Chunk:
    seq: int
    page_num: int  # 1-based exact page number
    char_start: int  # exact offset inside "\f".join(pages)
    char_end: int
    text: str


@dataclass(slots=True)
class _Span:
    text: str
    start: int
    end: int


def _word_spans(text: str, base_offset: int) -> list[_Span]:
    return [
        _Span(text=m.group(0), start=base_offset + m.start(), end=base_offset + m.end())
        for m in re.finditer(r"\S+", text)
    ]


def _paragraph_spans(page_text: str, page_offset: int) -> list[_Span]:
    """Return non-empty paragraph spans with exact offsets inside the document."""
    spans: list[_Span] = []
    pos = 0
    for part in re.split(r"(\n{2,})", page_text):
        part_len = len(part)
        if not part or part.isspace():
            pos += part_len
            continue
        leading = len(part) - len(part.lstrip())
        trailing = len(part) - len(part.rstrip())
        start = page_offset + pos + leading
        end = page_offset + pos + part_len - trailing
        spans.append(
            _Span(text=page_text[pos + leading : pos + part_len - trailing], start=start, end=end)
        )
        pos += part_len
    return spans


def _segment_spans(span: _Span, max_words: int) -> list[_Span]:
    """Split a paragraph span on sentences or fixed word windows without exceeding max_words."""
    words = _word_spans(span.text, span.start)
    if len(words) <= max_words:
        return [span]

    # Split on sentence boundaries inside span.text
    sent_breaks = [m.end() for m in re.finditer(r"(?<=[.!?])\s+", span.text)]
    boundaries = [0, *sent_breaks, len(span.text)]
    sentences: list[_Span] = []
    for a, b in zip(boundaries, boundaries[1:], strict=False):
        seg_raw = span.text[a:b]
        if not seg_raw.strip():
            continue
        lead = len(seg_raw) - len(seg_raw.lstrip())
        trail = len(seg_raw) - len(seg_raw.rstrip())
        sentences.append(
            _Span(
                text=seg_raw.strip(),
                start=span.start + a + lead,
                end=span.start + b - trail,
            )
        )

    out: list[_Span] = []
    for sent in sentences:
        sw = _word_spans(sent.text, sent.start)
        if len(sw) <= max_words:
            out.append(sent)
        else:
            for i in range(0, len(sw), max(1, max_words)):
                window = sw[i : i + max(1, max_words)]
                w_start = window[0].start
                w_end = window[-1].end
                out.append(
                    _Span(
                        text=span.text[w_start - span.start : w_end - span.start],
                        start=w_start,
                        end=w_end,
                    )
                )
    return out


def chunk_pages(
    pages: list[str],
    max_words: int = 400,
    overlap_words: int = 50,
) -> list[Chunk]:
    """Split pages into per-page overlapping :class:`Chunk` objects with exact offsets."""
    if not pages:
        return []

    max_words = max(1, max_words)
    overlap_words = max(0, min(overlap_words, max_words - 1))

    chunks: list[Chunk] = []
    seq = 0
    doc_offset = 0

    for page_idx, page_text in enumerate(pages):
        page_num = page_idx + 1
        para_spans = _paragraph_spans(page_text, doc_offset)
        segments: list[_Span] = []
        for p in para_spans:
            segments.extend(_segment_spans(p, max_words))

        if segments:
            cur_words: list[_Span] = []
            for seg in segments:
                seg_words = _word_spans(seg.text, seg.start)
                if cur_words and len(cur_words) + len(seg_words) > max_words:
                    chunks.append(
                        Chunk(
                            seq=seq,
                            page_num=page_num,
                            char_start=cur_words[0].start,
                            char_end=cur_words[-1].end,
                            text=" ".join(w.text for w in cur_words),
                        )
                    )
                    seq += 1
                    cur_words = cur_words[-overlap_words:] if overlap_words > 0 else []

                rem = seg_words
                while rem:
                    space = max_words - len(cur_words)
                    if space <= 0:
                        chunks.append(
                            Chunk(
                                seq=seq,
                                page_num=page_num,
                                char_start=cur_words[0].start,
                                char_end=cur_words[-1].end,
                                text=" ".join(w.text for w in cur_words),
                            )
                        )
                        seq += 1
                        cur_words = cur_words[-overlap_words:] if overlap_words > 0 else []
                        space = max_words - len(cur_words)
                    cur_words.extend(rem[:space])
                    rem = rem[space:]

            if cur_words:
                chunks.append(
                    Chunk(
                        seq=seq,
                        page_num=page_num,
                        char_start=cur_words[0].start,
                        char_end=cur_words[-1].end,
                        text=" ".join(w.text for w in cur_words),
                    )
                )
                seq += 1

        doc_offset += len(page_text) + 1  # +1 for '\f' separator between pages

    return chunks
