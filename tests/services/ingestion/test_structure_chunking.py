"""Unit tests for structure-aware chunking, cleaner hardening, and fence-aware splitting."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.documents import Document

from app.config import settings
from app.services import document_service, ingestion_service
from app.services.ingestion.chunker import chunk_document, recursive_chunker, structure_chunker
from app.services.ingestion.cleaner import clean_markdown
from app.services.ingestion.structure import (
    detect_structure,
    is_boilerplate_subheading,
    is_code_like_heading,
    normalize_title,
)


def test_cleaner_balances_unclosed_code_fence_across_pages():
    raw = (
        "<!-- Page number: 1 -->\n"
        "Intro text.\n"
        "```python\n"
        "x = 1\n"
        "<!-- Page number: 2 -->\n"
        "### **2.1 Clean Heading**\n"
        "Body on page two.\n"
    )
    cleaned = clean_markdown(raw)

    assert "### 2.1 Clean Heading" in cleaned
    # Page 1 code block must be closed before page 2 begins.
    p1_part, p2_part = cleaned.split("<!-- Page number: 2 -->")
    assert p1_part.count("```") == 2
    assert p2_part.count("```") == 0


def test_cleaner_does_not_treat_inline_triple_backtick_in_table_as_fence():
    raw = (
        "<!-- Page number: 1 -->\n"
        "|`96`|```|\n"
        "|---|---|\n"
        "|`97`|`a`|\n"
        "<!-- Page number: 2 -->\n"
        "### **3.2 Formatted strings**\n"
        "Normal body text.\n"
    )
    cleaned = clean_markdown(raw)

    assert "### 3.2 Formatted strings" in cleaned
    assert "### **3.2" not in cleaned


def test_cleaner_strips_html_inline_tags_in_headings_but_keeps_generics():
    raw = (
        "## <u>CHAPTER 1</u> Data Structures\n"
        "### Stack <T> and Node <p>\n"
        "Body keeps <u>underline</u> untouched.\n"
    )
    cleaned = clean_markdown(raw)

    assert "## CHAPTER 1 Data Structures" in cleaned
    assert "### Stack <T> and Node <p>" in cleaned
    assert "Body keeps <u>underline</u> untouched." in cleaned


def test_cleaner_strips_repeated_running_headers():
    pages = [
        f"<!-- Page number: {i} -->\nCourse Handbook\n\nContent on page {i}." for i in range(1, 7)
    ]
    cleaned = clean_markdown("\n\n".join(pages))

    assert "Course Handbook" not in cleaned
    assert "Content on page 1." in cleaned
    assert "Content on page 6." in cleaned


def test_structure_helpers_classify_code_and_boilerplate():
    assert is_code_like_heading("#include <iostream>")
    assert is_code_like_heading("# include <iostream>")
    assert is_code_like_heading("# x = 1")
    assert is_code_like_heading("###### `add(x, y);`")
    assert not is_code_like_heading("## 2. C++ Environment Setup")
    assert not is_code_like_heading("### 3.2 Built-in print()")

    assert is_boilerplate_subheading("Problem")
    assert is_boilerplate_subheading("Solution")
    assert is_boilerplate_subheading("Ví dụ")
    assert not is_boilerplate_subheading("1.5 Implementing a Priority Queue")
    assert normalize_title("Chương 1: Tổng quan") == "chuong1tongquan"


def test_detect_structure_routes_all_strategies():
    # 1. Passthrough for slides
    slide_plan = detect_structure("<!-- Slide number: 1 -->\n# Intro\nBody", {"type": "pptx"})
    assert slide_plan.strategy == "passthrough"

    # 2. Native PDF outline
    outline = [
        [1, "Table of Contents", 2],
        [1, "Chapter 1 Basics", 4],
        [2, "1.1 Variables", 4],
        [1, "Chapter 2 Loops", 6],
    ]
    md = "\n".join(f"<!-- Page number: {i} -->\nPage {i} text." for i in range(1, 8))
    outline_plan = detect_structure(md, {"type": "pdf", "outline": outline})
    assert outline_plan.strategy == "outline"
    assert outline_plan.toc_pages == frozenset({2, 3})

    # 3. Text ToC (Vietnamese plain list)
    vn_toc_md = (
        "<!-- Page number: 1 -->\n"
        "### Mục lục\n"
        "1. Giới thiệu chung ........ 2\n"
        "2. Kiến trúc hệ thống ...... 3\n"
        "3. Kết luận ................ 4\n"
        "<!-- Page number: 2 -->\n"
        "**1. Giới thiệu chung**\nNội dung chương 1.\n"
        "<!-- Page number: 3 -->\n"
        "**2. Kiến trúc hệ thống**\nNội dung chương 2.\n"
        "<!-- Page number: 4 -->\n"
        "**3. Kết luận**\nNội dung chương 3.\n"
    )
    toc_plan = detect_structure(vn_toc_md, {"type": "pdf"})
    assert toc_plan.strategy == "toc_text"
    assert toc_plan.matched_entries == 3

    # 4. Header fallback when ToC does not match body
    hdr_md = "# Intro\nBody 1.\n\n## Details\nBody 2."
    assert detect_structure(hdr_md, {"type": "pdf"}).strategy == "header"

    # 5. Flat prose fallback
    flat_md = "Just plain paragraphs without any headings at all.\n\nSecond paragraph."
    assert detect_structure(flat_md, {"type": "pdf"}).strategy == "flat"


def test_structure_chunker_outline_metadata_first_and_boilerplate_grouping():
    outline = [
        [1, "Contents", 2],
        [1, "Chapter 1 Data Structures", 3],
        [2, "1.1 Priority Queue", 3],
        [3, "Problem", 3],
        [3, "Solution", 4],
    ]
    md = (
        "<!-- Page number: 1 -->\nBook Cover Title\n"
        "<!-- Page number: 2 -->\nContents\n1.1 Priority Queue ... 3\n"
        "<!-- Page number: 3 -->\n"
        "### 1.1 Priority Queue\n"
        "#### Problem\nYou want a priority queue.\n"
        "# stray_comment = 1\n"
        "<!-- Page number: 4 -->\n"
        "#### Solution\nUse heapq module.\n"
    )
    chunks = structure_chunker(
        md, metadata={"file_name": "cookbook.pdf", "type": "pdf", "outline": outline}
    )

    # Contents page (page 2) is dropped; page numbers remain physical.
    pages = [c.metadata["page_number"] for c in chunks]
    assert 2 not in pages
    assert 3 in pages and 4 in pages

    # Neither synthetic `# Chapter 1` nor escaped `\#` is injected into page_content.
    for c in chunks:
        assert "\\#" not in c.page_content
        assert "outline" not in c.metadata

    p3 = next(c for c in chunks if "You want a priority queue." in c.page_content)
    p4 = next(c for c in chunks if "Use heapq module." in c.page_content)
    assert p3.metadata["section_path"] == "Chapter 1 Data Structures > 1.1 Priority Queue"
    # Problem (p3) and Solution (p4) share the exact same section_path for sibling continuity.
    assert p4.metadata["section_path"] == p3.metadata["section_path"]


def test_recursive_chunker_preserves_code_fences_and_coalesces_same_page_only():
    code = "```python\n" + "\n".join(f"x_{i} = {i}" for i in range(10)) + "\n```"
    doc = Document(
        page_content=f"Intro paragraph explaining the example.\n\n{code}\n\nClosing explanation sentence.",
        metadata={"page_number": 1, "section_path": "Ch1 > Sec1"},
    )
    chunks = recursive_chunker([doc], chunk_size=220, chunk_overlap=20, preserve_code_fences=True)
    for c in chunks:
        assert c.page_content.count("```") % 2 == 0

    # Coalescing merges tiny chunks on the SAME page, never across pages.
    tiny_docs = [
        Document(
            page_content="Short part A.",
            metadata={"document_id": "d1", "page_number": 1, "section_path": "Ch1 > S1"},
        ),
        Document(
            page_content="Short part B.",
            metadata={"document_id": "d1", "page_number": 1, "section_path": "Ch1 > S1"},
        ),
        Document(
            page_content="Short part C.",
            metadata={"document_id": "d1", "page_number": 2, "section_path": "Ch1 > S1"},
        ),
    ]
    merged = recursive_chunker(tiny_docs, chunk_size=500, chunk_overlap=0, min_chunk_size=100)
    assert len(merged) == 2
    assert merged[0].metadata["page_number"] == 1
    assert "Short part A." in merged[0].page_content and "Short part B." in merged[0].page_content
    assert merged[1].metadata["page_number"] == 2
    assert merged[1].page_content == "Short part C."


def test_chunk_document_auto_and_ingestion_service_integration(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "document_storage_dir", tmp_path)
    monkeypatch.setattr(settings, "chunking_strategy", "auto")
    path = tmp_path / "book.pdf"
    path.write_bytes(b"%PDF-1.4 dummy")
    record = SimpleNamespace(
        id=uuid.uuid4(),
        class_id=uuid.uuid4(),
        file_name="book.pdf",
        version=1,
        storage_path=str(path),
        status="processing",
    )
    db = MagicMock()
    qdrant = MagicMock()

    monkeypatch.setattr(document_service, "get_document", lambda _db, _id: record)
    monkeypatch.setattr(
        document_service,
        "build_qdrant_payload",
        lambda _r: {"file_name": "book.pdf", "type": "pdf"},
    )
    monkeypatch.setattr(document_service, "purge_document_vectors", MagicMock())

    def activate(_db, current):
        current.status = "indexed"
        db.commit()

    monkeypatch.setattr(document_service, "supersede_older_versions", activate)
    monkeypatch.setattr(
        ingestion_service,
        "_load_document",
        lambda _p: {
            "markdown": (
                "<!-- Page number: 1 -->\n## Chapter 1\nIntro content.\n"
                "<!-- Page number: 2 -->\n## Chapter 2\nSecond content."
            ),
            "metadata": {
                "type": "pdf",
                "outline": [[1, "Chapter 1", 1], [1, "Chapter 2", 2], [2, "2.1 Sub", 2]],
            },
            "images": {},
        },
    )
    monkeypatch.setattr(ingestion_service, "QdrantStore", lambda embeddings: qdrant)
    monkeypatch.setattr(ingestion_service, "GeminiEmbedding", lambda **_: object())

    ingestion_service.process_document(db, record.id)

    assert record.status == "indexed"
    indexed_chunks = qdrant.add_documents.call_args.args[0]
    assert len(indexed_chunks) == 2
    assert indexed_chunks[0].metadata["section_path"] == "Chapter 1"
    assert indexed_chunks[1].metadata["section_path"] == "Chapter 2"
    assert all("outline" not in c.metadata for c in indexed_chunks)


def test_toc_line_filter_preserves_gcc_slice_ssl_and_progress_across_all_routes():
    # Regression cases from checkpoint review:
    # 1. C++ Tutorial p.19 GCC output inside fenced code
    # 2. Python Cookbook p.36 fixed-width slice record
    # 3. Python Cookbook p.486 OpenSSL key generation dots
    # 4. Ordinary prose ellipses and numeric progress ("progress.....100")
    # 5. Actual ToC row on the same page is removed while body text survives
    sample_body = (
        "## 1.11 Naming a Slice\n"
        "1.11 Naming a Slice ................ 36\n"
        "Error! Bookmark not defined.\n"
        "Wait..... let us inspect the fixed-width record and progress.....100:\n"
        "record = '....................100          .......513.25     ..........'\n"
        "SHARES = slice(20,32)\n"
        "PRICE = slice(40,48)\n\n"
        "Generating a 1024 bit RSA private key ..........................................++++++\n"
        "The certificate file contains the public key presented to the remote peer.\n\n"
        "```\n"
        "$ g++ -v\n"
        "Target: i386-redhat-linux\n"
        "Configured with: ../configure --prefix=/usr .......\n"
        "Thread model: posix\n"
        "```\n"
    )

    # Header route
    hdr_chunks, hdr_plan = chunk_document(
        f"# Chapter 1\n\n{sample_body}",
        {"file_name": "sample.pdf", "type": "pdf"},
        strategy="auto",
        min_chunk_size=0,
    )
    assert hdr_plan.strategy == "header"
    joined_hdr = "\n".join(c.page_content for c in hdr_chunks)
    assert "i386-redhat-linux" in joined_hdr and "Thread model: posix" in joined_hdr
    assert "SHARES = slice(20,32)" in joined_hdr and "PRICE = slice(40,48)" in joined_hdr
    assert "certificate file contains the public key" in joined_hdr
    assert "progress.....100" in joined_hdr and "Wait..... let us inspect" in joined_hdr
    assert "1.11 Naming a Slice ................ 36" not in joined_hdr
    assert "Bookmark not defined" not in joined_hdr

    # Passthrough (slide) and legacy routes also preserve the non-ToC content
    slide_md = f"<!-- Slide number: 1 -->\n{sample_body}"
    slide_chunks, slide_plan = chunk_document(
        slide_md, {"file_name": "deck.pptx", "type": "pptx"}, strategy="auto"
    )
    assert slide_plan.strategy == "passthrough"
    joined_slide = "\n".join(c.page_content for c in slide_chunks)
    assert "SHARES = slice(20,32)" in joined_slide
    assert "Bookmark not defined" not in joined_slide


def test_oversized_code_splitter_preserves_indentation_blank_lines_tilde_and_long_lines():
    body_lines = [
        "def compute_metrics(items):",
        "    results = []",
        "",
        "    for idx, item in enumerate(items):",
    ] + [f"        results.append((idx, item + {i}))" for i in range(25)]
    code_block = "```python\n" + "\n".join(body_lines) + "\n```"
    assert len(code_block) > 800

    chunks = recursive_chunker(
        [Document(page_content=code_block, metadata={"page_number": 5})],
        chunk_size=400,
        chunk_overlap=0,
        preserve_code_fences=True,
    )
    assert len(chunks) >= 3
    reconstructed: list[str] = []
    for chunk in chunks:
        assert len(chunk.page_content) <= 400
        lines = chunk.page_content.split("\n")
        assert lines[0] == "```python"
        assert lines[-1] == "```"
        reconstructed.extend(lines[1:-1])

    assert reconstructed == body_lines
    assert "" in reconstructed  # blank line preserved
    assert any(
        ln.startswith("        results.append") for ln in reconstructed
    )  # 8-space indent preserved

    # Single source line longer than chunk_size with tilde fence: strictly bounded and lossless
    long_line = "x = '" + ("abcdefghij" * 95) + "'"  # 956 chars
    tilde_block = f"~~~bash\n{long_line}\n~~~"
    long_chunks = recursive_chunker(
        [Document(page_content=tilde_block)],
        chunk_size=300,
        chunk_overlap=0,
        preserve_code_fences=True,
    )
    assert len(long_chunks) >= 4
    assert all(len(c.page_content) <= 300 for c in long_chunks)
    assert all(
        c.page_content.startswith("~~~bash\n") and c.page_content.endswith("\n~~~")
        for c in long_chunks
    )
    rejoined_long = "".join(c.page_content.split("\n")[1] for c in long_chunks)
    assert rejoined_long == long_line


@pytest.mark.parametrize("pages,hits,keep", [(4, 4, True), (6, 3, False), (11, 5, True)])
def test_running_header_threshold_preserves_source_lines(pages, hits, keep):
    text = "\n".join(
        f"<!-- Page number: {i} -->\n"
        + ("Course Handbook\n" if i <= hits else "")
        + f"Distinct text for page {i}.\n"
        + "```py\n    return result\n```"
        for i in range(1, pages + 1)
    )
    cleaned = clean_markdown(text)
    assert ("Course Handbook" in cleaned) == keep
    assert cleaned.count("    return result") == pages
    assert cleaned.count("\n<!-- Page number:") == pages - 1


@pytest.mark.parametrize("entries_match", [True, False])
def test_mixed_text_contents_keeps_body_code_and_physical_pages(entries_match):
    topics = ["Alpha concepts", "Bravo concepts", "Charlie concepts"]
    rows = [f"{i}. {title} ... {i + 1}" for i, title in enumerate(topics, 1)]
    rows[1:1] = ["Foreword by the author.", "```text", "progress.....100", "```"]
    sections = [
        f"<!-- Page number: {i + 1} -->\n## {i}. {title if entries_match else 'Other'}\nBody {i}."
        for i, title in enumerate(topics, 1)
    ]
    md = "\n".join(["<!-- Page number: 1 -->", "Mục lục", *rows, *sections])
    chunks, plan = chunk_document(clean_markdown(md), strategy="auto")
    assert plan.strategy == ("toc_text" if entries_match else "header")
    first = "\n".join(c.page_content for c in chunks if c.metadata["page_number"] == 1)
    assert "Foreword by the author." in first and "```text\nprogress.....100\n```" in first
    assert "Mục lục" not in first and " ... " not in first
    assert {c.metadata["page_number"] for c in chunks} == {1, 2, 3, 4}


def test_excel_payload_keeps_separate_row_locators():
    raw = "## Notes - Row 2\nBody A\n## Notes - Row 3\nBody B"
    chunks, plan = chunk_document(raw, {"file_type": ".xlsx"}, strategy="auto")
    assert plan.strategy == "passthrough"
    assert [c.metadata["locator"] for c in chunks] == ["Notes - Row 2", "Notes - Row 3"]


def test_literal_page_break_and_long_closing_fence_preserve_code():
    block = "```html\n<!-- page break -->\n#include <stdio.h>\n\n\n````"
    assert block in clean_markdown(
        f"<!-- Page number: 1 -->\n{block}\n<!-- Page number: 2 -->\nBody."
    )


def test_preprocessor_only_page_is_searchable_and_toplevel_note_is_a_topic():
    md = "<!-- Page number: 1 -->\n# Intro\nIntroduction.\n<!-- Page number: 2 -->\n# define FLAG 1\n<!-- Page number: 3 -->\n# Note\nIndependent chapter."
    chunks, _ = chunk_document(md, strategy="auto")
    assert any(c.page_content == "# define FLAG 1" for c in chunks)
    assert chunks[-1].metadata["section_path"] == "Note"


def test_sparse_outline_does_not_drop_unbookmarked_body_pages():
    md = """<!-- Page number: 1 -->
Contents
Alpha ..... 4
Bravo ..... 5
**13. Appendices. . . . . . . 539**
**iv | Table of Contents**
**Table of Contents | v**
Foreword by the author.
<!-- Page number: 2 -->
A full page of introduction without a bookmark.
```text
Alpha ..... 4
```
<!-- Page number: 4 -->
# Alpha
Real material.
<!-- Page number: 5 -->
# Bravo
More material."""
    chunks, _ = chunk_document(md, outline=[[1, "Contents", 1], [1, "Alpha", 4], [1, "Bravo", 5]])
    pages = {c.metadata["page_number"]: c.page_content for c in chunks}
    assert pages[1] == "Foreword by the author."
    assert "A full page of introduction" in pages[2] and "```text\nAlpha ..... 4\n```" in pages[2]
    assert set(pages) == {1, 2, 4, 5}


def test_short_contents_removes_rows_but_not_code_or_later_data_table():
    md = """Contents
Overview ... 1
Basics ... 2
# Overview
A body paragraph that cites the Word message 'Bookmark not defined'.
## Basics
| Snapshot | Value |
| --- | --- |
| Progress | progress.....100 |
"""
    chunks, _ = chunk_document(md)
    body = "\n".join(c.page_content for c in chunks)
    assert "Overview ... 1" not in body and "Contents" not in body
    assert "cites the Word message" in body and "progress.....100" in body


def test_outline_range_keeps_source_ending_in_a_number():
    md = "<!-- Page number: 1 -->\nContents\nTopic one ..... 3\n<!-- Page number: 2 -->\nRequires Python 3\n<!-- Page number: 3 -->\nTopic one\n<!-- Page number: 4 -->\nTopic two"
    chunks, _ = chunk_document(
        md, outline=[[1, "Contents", 1], [1, "Topic one", 3], [1, "Topic two", 4]]
    )
    assert any(c.page_content == "Requires Python 3" for c in chunks)


@pytest.mark.parametrize("block", ["~~~sql\n" + "a " * 120, "```" + "x" * 90 + "\nbody\n```"])
def test_oversized_unclosed_or_unwrappable_code_stays_bounded(block):
    chunks = recursive_chunker(
        [Document(page_content=block)], chunk_size=60, chunk_overlap=0, preserve_code_fences=True
    )
    assert all(len(c.page_content) <= 60 for c in chunks)
    if block.startswith("~~~"):
        assert all(c.page_content.endswith("~~~") for c in chunks)
    else:
        assert "".join(c.page_content for c in chunks) == block


def test_varying_numeric_body_lines_stay_searchable_at_page_edges():
    raw = "\n".join(
        f"<!-- Page number: {page} -->\nError code {page}\nDescription on page {page}."
        for page in range(1, 7)
    )
    cleaned = clean_markdown(raw)
    assert all(f"Error code {page}" in cleaned for page in range(1, 7))


def _outline_chapter_pages(chapter_two_prefix: str) -> str:
    return (
        "<!-- Page number: 1 -->\n# Chapter 1 Intro\nIntro body about variables and loops.\n"
        "<!-- Page number: 2 -->\n## 1.1 Basics\nBasics body text.\n"
        f"<!-- Page number: 3 -->\n{chapter_two_prefix}# Chapter 2 Functions\nFunctions body.\n"
    )


_TWO_CHAPTER_OUTLINE = [[1, "Chapter 1 Intro", 1], [2, "1.1 Basics", 2], [1, "Chapter 2 Functions", 3]]


def test_outline_chapter_starting_mid_page_keeps_previous_tail_in_previous_chapter():
    tail = (
        "Closing remarks for the basics section that still belong to the first chapter "
        "and summarize its exercises.\n"
    )
    chunks, plan = chunk_document(
        _outline_chapter_pages(tail),
        {"file_name": "book.pdf", "type": "pdf"},
        outline=_TWO_CHAPTER_OUTLINE,
        min_chunk_size=0,
    )
    assert plan.strategy == "outline"
    tail_chunk = next(c for c in chunks if "Closing remarks" in c.page_content)
    chapter_two = next(c for c in chunks if "Functions body." in c.page_content)
    assert tail_chunk.metadata["page_number"] == 3
    assert tail_chunk.metadata["section_path"] == "Chapter 1 Intro > 1.1 Basics"
    assert chapter_two.metadata["section_path"] == "Chapter 2 Functions"


def test_outline_short_label_before_chapter_heading_joins_the_new_chapter():
    chunks, _ = chunk_document(
        _outline_chapter_pages("CHAPTER 2\n"),
        {"file_name": "book.pdf", "type": "pdf"},
        outline=_TWO_CHAPTER_OUTLINE,
        min_chunk_size=0,
    )
    label = next(c for c in chunks if c.page_content.startswith("CHAPTER 2"))
    assert label.metadata["section_path"] == "Chapter 2 Functions"


def test_outline_short_prose_before_chapter_heading_stays_in_previous_chapter():
    tail = "This concludes the proof of the preceding theorem."
    chunks, _ = chunk_document(
        _outline_chapter_pages(f"{tail}\n"),
        {"file_name": "book.pdf", "type": "pdf"},
        outline=_TWO_CHAPTER_OUTLINE,
        min_chunk_size=0,
    )

    tail_chunk = next(c for c in chunks if tail in c.page_content)
    assert tail_chunk.metadata["section_path"] == "Chapter 1 Intro > 1.1 Basics"


def test_coalesced_sibling_chunks_keep_headers_consistent_with_section_path():
    md = (
        "# Ch 1\n## 1.1 Alpha\nShort alpha body text.\n"
        "### 1.1.1 Deep A\nShort deep A body text.\n"
        "### 1.1.2 Deep B\nShort deep B body text.\n"
    )
    chunks, _ = chunk_document(md, {"file_name": "notes.md", "type": "md"}, min_chunk_size=250)
    merged = next(c for c in chunks if "Deep A" in c.page_content and "Deep B" in c.page_content)
    assert merged.metadata["section_path"] == "Ch 1 > 1.1 Alpha"
    assert merged.metadata["Header 2"] == "1.1 Alpha"
    assert "Header 3" not in merged.metadata
    assert merged.metadata["locator"] == "1.1 Alpha"


def test_cleaner_strips_varying_section_running_headers_only_in_long_books():
    titles = [
        "Alpha",
        "Bravo",
        "Charlie",
        "Delta",
        "Echo",
        "Foxtrot",
        "Golf",
        "Hotel",
        "India",
        "Juliet",
        "Kilo",
        "Lima",
    ]
    book_pages = [
        f"<!-- Page number: {i} -->\n"
        + (f"**1.{i}. {title} | {i}**\n" if i % 2 else f"**1.{i} • {title} {i}**\n")
        + f"Body paragraph on page {i}.\n"
        + "```text\n**1.9. Code Example | 9**\n```"
        for i, title in enumerate(titles, start=1)
    ]
    cleaned_book = clean_markdown("\n".join(book_pages))
    assert "Alpha | 1" not in cleaned_book
    assert "Bravo 2" not in cleaned_book
    assert "**1.9. Code Example | 9**" in cleaned_book
    assert cleaned_book.count("Body paragraph on page") == 12

    # Short documents (< 10 pages) must keep distinct bold pipe-labeled lines untouched.
    short_pages = [
        f"<!-- Page number: {i} -->\n**{title} | {i}**\nShort body {i}."
        for i, title in enumerate(titles[:6], start=1)
    ]
    cleaned_short = clean_markdown("\n".join(short_pages))
    assert all(f"**{title} | {i}**" in cleaned_short for i, title in enumerate(titles[:6], start=1))


def test_cleaner_keeps_varying_bold_margin_lines_with_data_values():
    rows = [("Stack capacity", "32"), ("Heap capacity", "256"), ("Retry budget", "3")]
    pages = [
        f"<!-- Page number: {i} -->\n**{label} | {value}**\nValue: {value}."
        for i, (label, value) in enumerate(rows, start=1)
    ]

    cleaned = clean_markdown("\n".join(pages))

    for label, value in rows:
        assert f"**{label} | {value}**" in cleaned
