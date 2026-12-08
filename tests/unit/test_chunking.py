"""Unit tests for the chunking module — no network, no DB."""

from retenera_ingest.chunking import chunk_pages


class TestChunkPages:
    def test_empty_input_returns_empty(self) -> None:
        assert chunk_pages([]) == []

    def test_blank_pages_return_empty(self) -> None:
        assert chunk_pages(["", "   ", "\n\n"]) == []

    def test_single_short_page_produces_one_chunk(self) -> None:
        chunks = chunk_pages(["Hello world. This is a test."])
        assert len(chunks) == 1
        assert chunks[0].seq == 0
        assert chunks[0].page_num == 1
        assert "Hello world" in chunks[0].text

    def test_no_empty_chunks(self) -> None:
        pages = [f"Paragraph {i}.\n\n" for i in range(50)]
        chunks = chunk_pages(pages, max_words=50, overlap_words=10)
        assert all(c.text.strip() for c in chunks), "Every chunk must be non-empty"

    def test_sequence_numbers_are_contiguous(self) -> None:
        pages = ["word " * 500]
        chunks = chunk_pages(pages, max_words=100, overlap_words=20)
        seqs = [c.seq for c in chunks]
        assert seqs == list(range(len(seqs))), "seq must be 0, 1, 2, …"

    def test_overlap_words_carried_into_next_chunk(self) -> None:
        # Build two clearly distinct paragraphs
        para1 = " ".join(f"a{i}" for i in range(60))
        para2 = " ".join(f"b{i}" for i in range(60))
        pages = [f"{para1}\n\n{para2}"]
        chunks = chunk_pages(pages, max_words=70, overlap_words=15)
        assert len(chunks) >= 2
        # The overlap words from chunk 0 should appear at the start of chunk 1
        last_words_chunk0 = chunks[0].text.split()[-15:]
        first_words_chunk1 = chunks[1].text.split()[: len(last_words_chunk0)]
        assert last_words_chunk0 == first_words_chunk1

    def test_char_offsets_are_non_negative(self) -> None:
        pages = ["Foo bar baz.\n\nQux quux quuz."]
        chunks = chunk_pages(pages)
        for c in chunks:
            assert c.char_start >= 0
            assert c.char_end >= c.char_start

    def test_multiple_pages_tracked(self) -> None:
        pages = ["Page one content.", "Page two content."]
        chunks = chunk_pages(pages)
        page_nums = {c.page_num for c in chunks}
        assert 1 in page_nums  # at least page 1 tracked

    def test_large_single_paragraph_split_correctly(self) -> None:
        big_para = "word " * 800
        chunks = chunk_pages([big_para], max_words=200, overlap_words=30)
        # Should produce multiple chunks
        assert len(chunks) >= 3
        for c in chunks:
            assert len(c.text.strip()) > 0

    def test_single_word_per_paragraph(self) -> None:
        pages = ["\n\n".join(str(i) for i in range(20))]
        chunks = chunk_pages(pages, max_words=5, overlap_words=1)
        assert len(chunks) > 0
        assert all(c.text.strip() for c in chunks)
