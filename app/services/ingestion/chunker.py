"""Split cleaned Markdown by page, heading, and size while preserving source locators."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from typing import Any, Literal, NamedTuple

from langchain_core.documents import Document
from langchain_text_splitters import MarkdownHeaderTextSplitter, RecursiveCharacterTextSplitter

from app.config.config import get_settings
from app.services.ingestion.fences import FENCE_LINE, outside_fences
from app.services.ingestion.fences import fenced_ranges as _fenced_ranges
from app.services.ingestion.structure import (
    HEADING_LINE,
    OutlineEntry,
    StructurePlan,
    clean_heading_title,
    detect_structure,
    entry_matches_line,
    is_boilerplate_subheading,
    is_code_like_heading,
    normalize_title,
)
from app.services.section_path import clean_section_path, is_corrupted_section_segment

__all__ = [
    "build_chunk_context",
    "chunk_document",
    "markdown_chunker",
    "recursive_chunker",
    "structure_chunker",
]


_LOCATOR_TAG_PATTERN = re.compile(
    r"<!--\s*(?:(Slide|Page)\s*number:\s*(\d+)|page\s*break)\s*-->",
    flags=re.IGNORECASE,
)


# A markdown table: header row, separator row, then zero or more data rows.
_TABLE_BLOCK = re.compile(
    r"^[ \t]*\|.*\|[ \t]*\r?\n"
    r"[ \t]*\|[ \t:|-]*-[ \t:|-]*\r?\n?"
    r"(?:[ \t]*\|.*\|[ \t]*(?:\r?\n|$))*",
    flags=re.MULTILINE,
)


class PageSection(NamedTuple):
    """Source content and its explicit or sequential page/slide locator."""

    text: str
    page_number: int | None
    slide_number: int | None
    locator_type: Literal["page", "slide", "unpaginated"]


def _get_deepest_header(metadata: dict[str, Any], ordered_keys: list[str]) -> str | None:
    """Return the deepest available markdown header from metadata."""
    return next((metadata[k] for k in reversed(ordered_keys) if metadata.get(k)), None)


def _build_section_path(metadata: dict[str, Any], ordered_keys: list[str]) -> str:
    """Build a hierarchical breadcrumb string from the shallowest to the deepest header."""
    return clean_section_path(
        " > ".join(metadata[k] for k in ordered_keys if metadata.get(k))
    )


def _inherit_headers(
    metadata: dict[str, Any],
    inherited: dict[str, str],
    ordered_keys: list[str],
) -> None:
    """Fill missing headers from `inherited`, but only until the chunk defines its own header.

    Once a chunk has its own header at some level, deeper inherited headers are stale
    and must not leak into it.
    """
    overridden = False
    for key in ordered_keys:
        if key in metadata:
            overridden = True
        elif not overridden and key in inherited and not is_corrupted_section_segment(
            inherited[key]
        ):
            metadata[key] = inherited[key]


def _split_into_sections(markdown: str) -> list[PageSection]:
    """Split Markdown into page/slide sections at locator markers.

    Numbered markers (``Page number: N`` / ``Slide number: N``) use their explicit
    number. Unnumbered ``page break`` markers are numbered sequentially, taking
    any text before the first marker into account. Markers inside fenced code
    blocks are ignored. With no locator markers, the whole input is one
    ``"unpaginated"`` section.
    """
    fences = _fenced_ranges(markdown)
    matches = [
        match
        for match in _LOCATOR_TAG_PATTERN.finditer(markdown)
        if not any(start <= match.start() < end for start, end in fences)
    ]
    if not matches:
        return [PageSection(markdown, None, None, "unpaginated")]

    is_slide = any((m.group(1) or "").lower() == "slide" for m in matches)
    loc_type: Literal["page", "slide"] = "slide" if is_slide else "page"
    sections: list[PageSection] = []

    # Count leading unnumbered page breaks occurring before any substantive text
    first_marker_pos = matches[0].start()
    pre_text = markdown[:first_marker_pos].strip()

    leading_page_breaks = 0
    if not pre_text and not is_slide:
        # Check how many unnumbered page breaks are at the very beginning before first text
        for m in matches:
            if m.group(2) is None:  # unnumbered page break
                leading_page_breaks += 1
            else:
                break

    page_offset = 0
    if pre_text:
        first_num = matches[0].group(2)
        num = int(first_num) if first_num else 1
        sections.append(PageSection(pre_text, num, num if is_slide else None, loc_type))
        page_offset = 1
    elif leading_page_breaks > 0:
        page_offset = leading_page_breaks

    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(markdown)
        block = markdown[match.end() : end].strip()
        if not block:
            continue

        tag_type = (match.group(1) or "").lower()
        tag_num = match.group(2)
        num = int(tag_num) if tag_num else (
            1 + page_offset + (idx - leading_page_breaks + 1 if not pre_text and leading_page_breaks > 0 else idx)
        )

        if tag_type == "slide" or (not tag_type and is_slide):
            sections.append(PageSection(block, num, num, "slide"))
        else:
            sections.append(PageSection(block, num, None, "page"))

    return sections


# Probable Table-of-Contents line outside fenced code:
# - Word broken TOC bookmark rows ("Error! Bookmark not defined"), or
# - A heading/entry label followed by >=4 dot leaders and a trailing Roman/Arabic page number.
_TOC_BOOKMARK_ERR_RE = re.compile(r"Bookmark\s+not\s+defined", re.IGNORECASE)
_TOC_DOT_ROW_RE = re.compile(
    r"^(?:\|?\s*(?:[-*+]\s+)?\*{0,2}(?:\d+(?:\.\d+)*\.?\s*\|\s*\*{0,2}|\|\s*\*{0,2})?)"
    r"([^\n|`'=]{2,140}?)\.{4,}[ \t]*([ivxlcdm]{1,8}|\d{1,4})\*{0,2}\s*\|?\s*$",
    re.IGNORECASE,
)
_COMPACT_PROGRESS_RE = re.compile(r"^[A-Za-z0-9_./:-]+\.{4,}\d+%?$")


def _is_toc_line(line: str) -> bool:
    """Return True only when a single non-fenced line looks like a Table of Contents row."""
    stripped = line.strip()
    if not stripped:
        return False
    has_dots = "...." in stripped
    if not has_dots and "bookmark" not in stripped.lower():
        return False
    if (not has_dots or "bookmark" in stripped.lower()) and _TOC_BOOKMARK_ERR_RE.search(stripped) and (
        stripped.startswith("|")
        or re.fullmatch(r"(?:Error!\s*)?Bookmark\s+not\s+defined\.?", stripped, re.IGNORECASE)
        or re.search(r"\.{3,}\s*(?:Error!\s*)?Bookmark", stripped, re.IGNORECASE)
    ):
        return True
    if not has_dots or _COMPACT_PROGRESS_RE.match(stripped):
        return False
    match = _TOC_DOT_ROW_RE.match(stripped)
    if not match:
        return False
    lead = match.group(1).strip()
    # Require real title characters (letters) so numeric rulers/masks like "....100" are kept.
    return any(ch.isalpha() for ch in lead)


def _prune_toc_lines_and_check_body(content: str) -> str:
    """Remove ToC-shaped lines outside fenced code and return remaining content (or '' if ghost)."""
    clean = content.strip()
    if not clean:
        return ""

    lines = clean.splitlines()
    if "...." in clean or "bookmark" in clean.lower():
        if "```" in clean or "~~~" in clean:
            kept = [
                line
                for line, outside in zip(lines, outside_fences(lines))
                if not outside or not _is_toc_line(line)
            ]
        else:
            kept = [line for line in lines if not _is_toc_line(line)]
    else:
        kept = lines

    if any(
        line.strip()
        and (
            not line.startswith("#")
            or not HEADING_LINE.match(line)
            or is_code_like_heading(line)
        )
        for line in kept
    ):
        return clean if kept is lines and "\r" not in clean else "\n".join(kept).strip()
    return ""


def _prune_outline_contents(text: str, titles: set[str]) -> str:
    """Remove printed entries even when a bookmark range also contains unlisted prose."""
    lines = text.splitlines()
    kept = []
    for line, outside in zip(lines, outside_fences(lines)):
        if outside and line.strip():
            # PDF extraction can wrap entries across cells or pack many entries onto one line.
            label = re.sub(r"<br\s*/?>|[*_#]", "", line, flags=re.IGNORECASE).strip(" |")
            # Running labels in printed books alternate between "iv | Contents" and "Contents | v".
            contents_label = re.fullmatch(
                r"(?:(?:[ivxlcdm]+|\d+)\s*\|\s*)?(?:table of contents|contents|mục lục)"
                r"(?:\s*\|\s*(?:[ivxlcdm]+|\d+))?",
                label,
                re.IGNORECASE,
            )
            # A trailing number alone can be body text, e.g. "Requires Python 3".
            page_suffix = re.search(r"(?:^|\s)(?:\d+|[ivxlcdm]{1,8})$", label, re.IGNORECASE)
            catalog_row = False
            if page_suffix:
                entry = normalize_title(label[: page_suffix.start()])
                catalog_row = (
                    not entry
                    or line.startswith("|")
                    or re.search(r"(?:\.\s*){3,}", label)
                    or any(entry.startswith(title) for title in titles if title)
                )
            if (
                contents_label
                or re.fullmatch(r"[-: |]*", label)
                or catalog_row
                or _is_toc_line(line)
                or (line.startswith("|") and re.match(r"\d+(?:\.\d+)+[. ]", label))
            ):
                continue
        kept.append(line)
    return "\n".join(kept)


def _is_ghost_or_toc_chunk(content: str) -> bool:
    """Backward-compatible predicate returning True when a chunk holds no searchable body."""
    return not _prune_toc_lines_and_check_body(content)


def _apply_locator(
    metadata: dict[str, Any],
    section: PageSection,
    ordered_keys: list[str],
    default_label: str,
) -> None:
    """Write page/slide/locator fields into chunk metadata.

    Slides also set ``page_number`` so downstream citations can use a single
    numeric field for both PDF pages and presentation slides.
    """
    if section.locator_type == "slide" and section.slide_number is not None:
        n = section.slide_number
        metadata.update(slide_number=n, page_number=n, locator=f"Slide {n}")
    elif section.locator_type == "page" and section.page_number is not None:
        n = section.page_number
        metadata.update(page_number=n, locator=f"Page {n}")
    else:
        metadata.pop("page_number", None)
        metadata["locator"] = _get_deepest_header(metadata, ordered_keys) or default_label


def markdown_chunker(
    markdown: str,
    metadata: dict[str, Any] | None = None,
    headers_to_split_on: list[tuple[str, str]] | None = None,
) -> list[Document]:
    """Split normalized Markdown by page and heading, retaining source headings.

    Chunks inherit active parent headers across pages and receive section_path
    and locator metadata. Heading normalization belongs to clean_markdown.
    """
    settings = get_settings()
    headers = headers_to_split_on or settings.headers_to_split_on
    base_meta = metadata or {}

    # Map header depth -> metadata key, ordered from shallowest to deepest
    levels = {len(marker): key for marker, key in headers}
    ordered_keys = [levels[depth] for depth in sorted(levels)]
    default_label = base_meta.get("file_name", "Document")

    splitter = MarkdownHeaderTextSplitter(headers_to_split_on=headers, strip_headers=False)

    output_chunks: list[Document] = []
    carried_headers: dict[str, str] = {}

    for section in _split_into_sections(markdown):
        page_text = section.text.strip()
        if not page_text:
            continue

        start_headers = carried_headers
        # Protect complete fences: the library handles only triple fences and
        # otherwise strips indentation from source code.
        code_blocks: dict[str, str] = {}
        for start, end in reversed(_fenced_ranges(page_text)):
            placeholder = uuid.uuid4().hex
            code_blocks[placeholder] = page_text[start:end].rstrip("\n")
            page_text = page_text[:start] + placeholder + "\n" + page_text[end:]
        page_chunks = splitter.split_text(page_text)

        for chunk in page_chunks:
            for placeholder, code in code_blocks.items():
                chunk.page_content = chunk.page_content.replace(placeholder, code)
            meta = chunk.metadata

            _inherit_headers(meta, start_headers, ordered_keys)

            chunk.metadata = meta = {**base_meta, **meta}

            section_path = _build_section_path(meta, ordered_keys)
            if section_path:
                meta["section_path"] = section_path
            _apply_locator(meta, section, ordered_keys, default_label)

            chunk.page_content = _prune_toc_lines_and_check_body(chunk.page_content)
            if chunk.page_content:
                output_chunks.append(chunk)

        if page_chunks:
            carried_headers = {
                key: page_chunks[-1].metadata[key]
                for key in ordered_keys
                if key in page_chunks[-1].metadata
            }

    return output_chunks


def _split_table_rows(table_text: str, max_chunk_size: int) -> list[str]:
    """Pack consecutive source rows without inserting repeated headers."""
    lines = [line.strip() for line in table_text.splitlines() if line.strip()]
    chunks: list[str] = []
    rows: list[str] = []
    length = 0

    for row in lines:
        row_len = len(row) + (1 if rows else 0)
        if rows and length + row_len > max_chunk_size:
            chunks.append("\n".join(rows))
            rows, length = [], 0
            row_len = len(row)
        rows.append(row)
        length += row_len

    if rows:
        chunks.append("\n".join(rows))

    return chunks


def _set_header_level(
    active: dict[str, str],
    ordered_keys: list[str],
    level: int,
    title: str,
) -> dict[str, str]:
    """Return updated header stack with ``level`` set and deeper levels cleared."""
    cleaned = clean_heading_title(title)
    norm_cleaned = normalize_title(cleaned) if cleaned else ""
    # If this heading repeats an already-active ancestor (e.g. outline L2 == body H3),
    # anchor it at the ancestor's depth instead of duplicating the segment in section_path.
    effective_level = level
    if norm_cleaned:
        for idx, key in enumerate(ordered_keys[: min(level, len(ordered_keys))]):
            if key in active and normalize_title(active[key]) == norm_cleaned:
                effective_level = idx + 1
                break

    clamped = min(max(effective_level, 1), len(ordered_keys))
    updated = {k: active[k] for i, k in enumerate(ordered_keys) if i < clamped - 1 and k in active}
    if cleaned and not is_corrupted_section_segment(cleaned):
        updated[ordered_keys[clamped - 1]] = cleaned
    return updated


# Body text before a bookmarked chapter heading that is at least this long belongs to
# the previous chapter. Shorter prefixes are usually labels such as "CHAPTER 2".
_MID_PAGE_PREFIX_CHARS = 40
_CHAPTER_LABEL = re.compile(r"^(?:chapter|chap(?:itre)?|chương)\s+\d+\s*[:.]?\s*$", re.IGNORECASE)


def _chapter_starts_mid_page(
    lines: list[str],
    outside_flags: list[bool] | None,
    page_titles: Mapping[str, OutlineEntry],
) -> bool:
    """Return True when substantial body text precedes the page's bookmarked chapter heading."""
    for idx, line in enumerate(lines):
        if outside_flags is not None and not outside_flags[idx]:
            continue
        stripped = line.strip()
        if not stripped.startswith("#"):
            continue
        match = HEADING_LINE.match(stripped)
        if match and normalize_title(match.group(2)) in page_titles:
            prefix = _prune_toc_lines_and_check_body("\n".join(lines[:idx]))
            return len(prefix) >= _MID_PAGE_PREFIX_CHARS and not _CHAPTER_LABEL.fullmatch(
                prefix.strip()
            )
    return False


def structure_chunker(
    markdown: str,
    metadata: dict[str, Any] | None = None,
    headers_to_split_on: list[tuple[str, str]] | None = None,
    plan: StructurePlan | None = None,
) -> list[Document]:
    """Split cleaned Markdown using deterministic structure routing (Metadata-First)."""
    settings = get_settings()
    headers = headers_to_split_on or settings.headers_to_split_on
    raw_meta = dict(metadata or {})
    resolved_plan = plan or detect_structure(markdown, raw_meta)
    base_meta = {k: v for k, v in raw_meta.items() if k != "outline"}

    if resolved_plan.strategy == "passthrough":
        return markdown_chunker(markdown, metadata=base_meta, headers_to_split_on=headers)

    levels = {len(marker): key for marker, key in headers}
    ordered_keys = [levels[depth] for depth in sorted(levels)]
    default_label = base_meta.get("file_name", "Document")

    if resolved_plan.toc_lines:
        markdown = "\n".join(
            line for i, line in enumerate(markdown.splitlines()) if i not in resolved_plan.toc_lines
        )
    sections = _split_into_sections(markdown)

    if resolved_plan.strategy == "flat":
        out: list[Document] = []
        for sec in sections:
            if body := _prune_toc_lines_and_check_body(sec.text):
                meta = dict(base_meta)
                _apply_locator(meta, sec, ordered_keys, default_label)
                out.append(Document(page_content=body, metadata=meta))
        return out

    l1_by_page: dict[int, list[OutlineEntry]] = {}
    outline_by_page: dict[int, list[OutlineEntry]] = {}
    if resolved_plan.strategy == "outline":
        for entry in resolved_plan.entries:
            if entry.page is not None:
                (l1_by_page if entry.level == 1 else outline_by_page).setdefault(
                    entry.page, []
                ).append(entry)

    contents_titles = (
        {
            normalize_title(re.sub(r"^(?:chapter|chương)\s+", "", e.title, flags=re.IGNORECASE))
            for e in resolved_plan.entries
        }
        if resolved_plan.toc_pages
        else set()
    )
    toc_entries = resolved_plan.entries if resolved_plan.strategy == "toc_text" else ()
    toc_cursor = toc_part_offset = active_outline_depth = 0
    used_outline: set[OutlineEntry] = set()
    active_headers: dict[str, str] = {}
    output_chunks: list[Document] = []

    def flush(buf_lines: list[str], block_headers: dict[str, str], sec: PageSection) -> None:
        text = _prune_toc_lines_and_check_body("\n".join(buf_lines))
        if not text:
            return
        meta = {**base_meta, **block_headers}
        if section_path := _build_section_path(meta, ordered_keys):
            meta["section_path"] = section_path
        _apply_locator(meta, sec, ordered_keys, default_label)
        output_chunks.append(Document(page_content=text, metadata=meta))

    def match_entry_for_line(line: str, page_num: int | None) -> OutlineEntry | None:
        nonlocal toc_cursor
        if resolved_plan.strategy == "outline" and page_num is not None:
            # Allow +-1 page tolerance only when line is formatted as a heading/bold,
            # preventing Chapter Outline bullet items on page N from consuming page N+1 entries.
            is_formatted_heading = line.startswith("#") or (
                line.startswith("**") and line.endswith("**")
            )
            pages_to_check = (
                (page_num, page_num - 1, page_num + 1)
                if is_formatted_heading
                else (page_num, page_num - 1)
            )
            for p in pages_to_check:
                for entry in outline_by_page.get(p, ()):
                    if entry not in used_outline and entry_matches_line(entry, line):
                        used_outline.add(entry)
                        return entry
        elif resolved_plan.strategy == "toc_text":
            for idx in range(toc_cursor, min(len(toc_entries), toc_cursor + 12)):
                if entry_matches_line(toc_entries[idx], line):
                    toc_cursor = idx + 1
                    return toc_entries[idx]
        return None

    for section in sections:
        page_text = section.text
        if section.page_number in resolved_plan.toc_pages:
            page_text = _prune_outline_contents(page_text, contents_titles)
        if not page_text.strip():
            continue

        page_l1 = l1_by_page.get(section.page_number, [])
        page_titles = {normalize_title(e.title): e for e in page_l1}
        lines = page_text.splitlines()
        outside_flags = (
            list(outside_fences(lines))
            if ("```" in page_text or "~~~" in page_text)
            else None
        )
        if page_l1 and not _chapter_starts_mid_page(lines, outside_flags, page_titles):
            active_headers = _set_header_level(active_headers, ordered_keys, 1, page_l1[0].title)
            active_outline_depth = 1

        can_match_entry = (
            resolved_plan.strategy == "toc_text"
            or (
                resolved_plan.strategy == "outline"
                and section.page_number is not None
                and any(
                    entry not in used_outline
                    for p in (
                        section.page_number,
                        section.page_number - 1,
                        section.page_number + 1,
                    )
                    for entry in outline_by_page.get(p, ())
                )
            )
        )

        buf: list[str] = []
        for idx, line in enumerate(lines):
            if outside_flags is not None and not outside_flags[idx]:
                buf.append(line)
                continue

            stripped = line.strip()
            h_match = HEADING_LINE.match(stripped) if stripped.startswith("#") else None

            chapter = (
                page_titles.get(normalize_title(h_match.group(2))) if h_match and page_l1 else None
            )
            matched = chapter or (
                match_entry_for_line(stripped, section.page_number) if can_match_entry else None
            )
            if matched:
                if (
                    matched.level >= 3
                    and active_headers
                    and is_boilerplate_subheading(matched.title)
                ):
                    buf.append(line)
                    continue
                title, target_level = matched.title, matched.level
                if resolved_plan.strategy == "toc_text" and matched.number:
                    if active_headers.get(ordered_keys[0]) and not re.match(
                        r"^\d+\.", active_headers[ordered_keys[0]]
                    ):
                        toc_part_offset = 1
                    target_level += toc_part_offset
                if resolved_plan.strategy == "outline":
                    active_outline_depth = min(target_level, len(ordered_keys))
            elif h_match:
                hash_level = len(h_match.group(1))
                title = clean_heading_title(h_match.group(2))
                if (
                    hash_level not in levels
                    or is_code_like_heading(stripped)
                    or is_corrupted_section_segment(title)
                    or (active_outline_depth and hash_level == 1)
                    or (hash_level > 1 and active_headers and is_boilerplate_subheading(title))
                ):
                    buf.append(line)
                    continue
                target_level = max(hash_level, active_outline_depth + 1)
            else:
                buf.append(line)
                continue

            if buf:
                flush(buf, active_headers, section)
                buf = []
            active_headers = _set_header_level(active_headers, ordered_keys, target_level, title)
            buf.append(line)

        if buf:
            flush(buf, active_headers, section)

    return output_chunks


def _segment_blocks(
    text: str,
    *,
    include_code_fences: bool = True,
) -> list[tuple[str, Literal["text", "table", "code"]]]:
    """Separate Markdown tables, fenced code blocks, and prose segments in order."""
    fences = _fenced_ranges(text)
    spans: list[tuple[int, int, Literal["table", "code"]]] = (
        [(start, end, "code") for start, end in fences] if include_code_fences else []
    )
    for match in _TABLE_BLOCK.finditer(text):
        if not any(start <= match.start() < end for start, end in fences):
            spans.append((match.start(), match.end(), "table"))
    spans.sort(key=lambda item: item[0])

    segments: list[tuple[str, Literal["text", "table", "code"]]] = []
    cursor = 0
    for start, end, kind in spans:
        if start < cursor:
            continue
        if text[cursor:start].strip():
            segments.append((text[cursor:start].strip(), "text"))
        if text[start:end].strip():
            segments.append((text[start:end].strip(), kind))
        cursor = end
    if text[cursor:].strip():
        segments.append((text[cursor:].strip(), "text"))
    return segments


def _split_oversized_code_block(block: str, max_chunk_size: int) -> list[str]:
    """Split a fenced code block > max_chunk_size while preserving indentation, blank lines, and fence tags."""
    lines = block.split("\n")
    opening = FENCE_LINE.match(lines[0].strip())
    assert opening is not None  # _segment_blocks identified this fence.
    open_fence = lines[0]
    close_fence = opening.group(1)
    body = lines[1:]
    if (
        body
        and body[-1].strip().startswith(close_fence)
        and set(body[-1].strip()) == {close_fence[0]}
    ):
        close_fence = body.pop().strip()
    budget = max_chunk_size - len(open_fence) - len(close_fence) - 2
    if budget <= 0:
        # Even an empty wrapper would exceed the budget. Preserve the source literally.
        return [block[i : i + max_chunk_size] for i in range(0, len(block), max_chunk_size)]

    parts: list[str] = []
    cur: list[str] = []
    cur_len = 0

    def emit() -> None:
        nonlocal cur, cur_len
        if cur:
            parts.append(f"{open_fence}\n" + "\n".join(cur) + f"\n{close_fence}")
            cur, cur_len = [], 0

    for code_line in body:
        if len(code_line) > budget:
            emit()
            for start in range(0, len(code_line), budget):
                parts.append(f"{open_fence}\n{code_line[start : start + budget]}\n{close_fence}")
            continue
        added = len(code_line) + (1 if cur else 0)
        if cur and cur_len + added > budget:
            emit()
            added = len(code_line)
        cur.append(code_line)
        cur_len += added

    emit()
    return parts or [block]


def _split_chunk(
    doc: Document,
    splitter: RecursiveCharacterTextSplitter,
    chunk_size: int,
    preserve_code_fences: bool = False,
) -> list[Document]:
    """Split source content while preserving table headers and (optionally) fenced code blocks."""
    text = doc.page_content
    has_table = "|" in text
    has_fence = preserve_code_fences and ("```" in text or "~~~" in text)

    if len(text) <= chunk_size:
        cleaned = text.strip()
        return [Document(page_content=cleaned, metadata=dict(doc.metadata))] if cleaned else []
    if not has_table and not has_fence:
        return splitter.split_documents([doc])

    chunks: list[Document] = []
    pending: list[str] = []
    pending_len = 0

    def flush_pending() -> None:
        nonlocal pending, pending_len
        if not pending:
            return
        combined = "\n\n".join(pending)
        target = Document(page_content=combined, metadata=dict(doc.metadata))
        chunks.append(target)
        pending, pending_len = [], 0

    for segment, kind in _segment_blocks(text, include_code_fences=has_fence):
        if kind == "table":
            flush_pending()
            header = "\n".join(segment.strip().splitlines()[:2])
            for part in _split_table_rows(segment, chunk_size):
                sub = Document(page_content=part, metadata={**doc.metadata, "table_header": header})
                chunks.extend(splitter.split_documents([sub]))
        elif has_fence and len(segment) <= chunk_size:
            if pending and pending_len + len(segment) + 2 <= chunk_size:
                pending.append(segment)
                pending_len += len(segment) + 2
            else:
                flush_pending()
                pending, pending_len = [segment], len(segment)
        elif kind == "code":
            flush_pending()
            for part in _split_oversized_code_block(segment, chunk_size):
                chunks.append(Document(page_content=part, metadata=dict(doc.metadata)))
        else:
            flush_pending()
            chunks.extend(
                splitter.split_documents(
                    [Document(page_content=segment, metadata=dict(doc.metadata))]
                )
            )

    flush_pending()
    return chunks


def _section_parent_prefix(path: str | None) -> str:
    """Return up to the first two segments of a section_path as the parent scope."""
    if not path:
        return ""
    return " > ".join([p.strip() for p in path.split(" > ") if p.strip()][:2])


def _can_coalesce(
    first: Document, second: Document, min_chunk_size: int, max_chunk_size: int
) -> bool:
    """Return True if two adjacent chunks may be merged without crossing page or topic boundaries."""
    if len(first.page_content) >= min_chunk_size and len(second.page_content) >= min_chunk_size:
        return False
    if len(first.page_content) + len(second.page_content) + 2 > max_chunk_size:
        return False

    m1, m2 = first.metadata, second.metadata
    if any(
        m1.get(k) != m2.get(k)
        for k in ("document_id", "page_number", "slide_number", "table_header")
    ):
        return False

    p1, p2 = m1.get("section_path") or "", m2.get("section_path") or ""
    if p1 == p2:
        return True
    parent1 = _section_parent_prefix(p1)
    return bool(parent1 and parent1 == _section_parent_prefix(p2))


def _truncate_headers(metadata: dict[str, Any], shared_path: str, header_keys: list[str]) -> None:
    """Keep section_path, header fields and heading locator at the shared parent depth."""
    depth = len(shared_path.split(" > "))
    present = [key for key in header_keys if metadata.get(key)]
    dropped = {metadata.pop(key) for key in present[depth:]}
    metadata["section_path"] = shared_path
    if "page_number" not in metadata and "slide_number" not in metadata and metadata.get("locator") in dropped:
        metadata["locator"] = _get_deepest_header(metadata, header_keys) or metadata["locator"]


def _coalesce_small_chunks(
    chunks: list[Document],
    min_chunk_size: int,
    max_chunk_size: int,
    headers_to_split_on: list[tuple[str, str]] | None = None,
) -> list[Document]:
    """Merge tiny adjacent chunks on the same page and within the same section."""
    if min_chunk_size <= 0 or len(chunks) < 2:
        return chunks

    headers = headers_to_split_on or get_settings().headers_to_split_on
    header_keys = [key for _, key in sorted(headers, key=lambda item: len(item[0]))]

    merged: list[Document] = [chunks[0]]
    for current in chunks[1:]:
        prev = merged[-1]
        if _can_coalesce(prev, current, min_chunk_size, max_chunk_size):
            p1 = prev.metadata.get("section_path") or ""
            p2 = current.metadata.get("section_path") or ""
            new_meta = dict(
                prev.metadata
                if len(prev.page_content) >= len(current.page_content)
                else current.metadata
            )
            if p1 != p2 and (shared := _section_parent_prefix(p1)):
                _truncate_headers(new_meta, shared, header_keys)
            merged[-1] = Document(
                page_content=f"{prev.page_content}\n\n{current.page_content}",
                metadata=new_meta,
            )
        else:
            merged.append(current)
    return merged


def recursive_chunker(
    documents: list[Document],
    chunk_size: int | None = None,
    chunk_overlap: int | None = None,
    separators: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    *,
    preserve_code_fences: bool = False,
    min_chunk_size: int = 0,
    headers_to_split_on: list[tuple[str, str]] | None = None,
) -> list[Document]:
    """Bound source chunks by character count without merging across incompatible boundaries.

    Tables are packed by row, with oversized rows split recursively. When
    ``preserve_code_fences`` is enabled, fenced code blocks <= chunk_size stay
    intact. When ``min_chunk_size > 0``, tiny chunks on the same physical page
    and section are coalesced up to ``chunk_size``.
    """
    settings = get_settings()
    size = chunk_size if chunk_size is not None else settings.chunk_size
    overlap = chunk_overlap if chunk_overlap is not None else settings.chunk_overlap
    seps = list(separators if separators is not None else settings.separators)
    if "" not in seps:
        seps.append("")

    splitter = RecursiveCharacterTextSplitter(
        separators=seps,
        chunk_size=size,
        chunk_overlap=overlap,
        keep_separator="end",
    )

    raw_chunks: list[Document] = []
    for doc in documents:
        raw_chunks.extend(
            _split_chunk(doc, splitter, size, preserve_code_fences=preserve_code_fences)
        )

    if min_chunk_size > 0:
        raw_chunks = _coalesce_small_chunks(
            raw_chunks,
            min_chunk_size=min_chunk_size,
            max_chunk_size=size,
            headers_to_split_on=headers_to_split_on,
        )
        raw_chunks = [c for c in raw_chunks if not _is_ghost_or_toc_chunk(c.page_content)]

    if metadata:
        for chunk in raw_chunks:
            chunk.metadata.update(metadata)
    return raw_chunks


def chunk_document(
    markdown: str,
    metadata: dict[str, Any] | None = None,
    *,
    outline: list[list[Any]] | None = None,
    strategy: Literal["legacy", "auto"] | None = None,
    chunk_size: int | None = None,
    chunk_overlap: int | None = None,
    min_chunk_size: int | None = None,
    headers_to_split_on: list[tuple[str, str]] | None = None,
) -> tuple[list[Document], StructurePlan]:
    """Unified entry point supporting both ``legacy`` and structure-aware ``auto`` chunking."""
    settings = get_settings()
    mode = strategy or settings.chunking_strategy
    base_meta = {k: v for k, v in (metadata or {}).items() if k != "outline"}

    if mode == "legacy":
        docs = markdown_chunker(
            markdown, metadata=base_meta, headers_to_split_on=headers_to_split_on
        )
        chunks = recursive_chunker(docs, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
        return chunks, StructurePlan(strategy="header", reason="legacy mode")

    detect_meta = dict(metadata or {})
    if outline is not None:
        detect_meta["outline"] = outline
    plan = detect_structure(markdown, detect_meta)
    docs = structure_chunker(
        markdown,
        metadata=base_meta,
        headers_to_split_on=headers_to_split_on,
        plan=plan,
    )
    resolved_min = (
        min_chunk_size
        if min_chunk_size is not None
        else (0 if plan.strategy == "passthrough" else settings.min_chunk_size)
    )
    chunks = recursive_chunker(
        docs,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        preserve_code_fences=plan.strategy != "passthrough",
        min_chunk_size=resolved_min,
        headers_to_split_on=headers_to_split_on,
    )
    return chunks, plan


def build_chunk_context(content: str, metadata: Mapping[str, Any]) -> str:
    """Add retrieval context without changing the source used for citations."""
    parts: list[str] = []
    section_path = metadata.get("section_path")
    if not section_path:
        headers = [
            str(metadata.get(f"Header {i}"))
            for i in range(1, 7)
            if metadata.get(f"Header {i}")
        ]
        if headers:
            section_path = " > ".join(headers)
    if section_path:
        parts.append(f"Section: {section_path}")
    table_header = metadata.get("table_header")
    if table_header and not content.lstrip().startswith(table_header):
        parts.append(table_header)
    return "\n".join([*parts, content])
