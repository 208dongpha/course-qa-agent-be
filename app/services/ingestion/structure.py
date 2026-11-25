"""Deterministic document structure detection for structure-aware chunking.

Routes documents without LLM calls:
1. ``passthrough`` — slides and spreadsheets with specialized locators.
2. ``outline`` — native PDF bookmarks (``pymupdf.Document.get_toc``).
3. ``toc_text`` — Table of Contents block inside extracted Markdown.
4. ``header`` — standard Markdown headings (``#``..``####``).
5. ``flat`` — unheaded prose routed directly to recursive splitting.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal

from app.services.ingestion.cleaner import strip_emphasis
from app.services.ingestion.fences import outside_fences

__all__ = [
    "HEADING_LINE",
    "OutlineEntry",
    "StructurePlan",
    "clean_heading_title",
    "detect_structure",
    "entry_matches_line",
    "is_boilerplate_subheading",
    "is_code_like_heading",
    "normalize_title",
]

StrategyName = Literal["passthrough", "outline", "toc_text", "header", "flat"]

_PAGE_TAG_RE = re.compile(
    r"^\s*<!--\s*(?:(Slide|Page)\s*number:\s*(\d+)|page\s*break)\s*-->\s*$",
    re.IGNORECASE,
)
HEADING_LINE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_TOC_HEADER_RE = re.compile(
    r"^(?:#{1,6}\s+)?\*{0,2}(?:table\s+of\s+contents|contents|mục\s+lục)\*{0,2}\s*$",
    re.IGNORECASE,
)
_TOC_TITLE_NORMS = frozenset({"tableofcontents", "contents", "mucluc"})
_TABLE_TOC_END = re.compile(
    r"(?:\.{3,}[ \t]*(?:[ivxlcdm]+|\d+)|Error!\s*Bookmark not defined\.?)\**\s*\|$",
    re.IGNORECASE,
)

_TABLE_TOC_NUM_RE = re.compile(
    r"^\|\s*\*{0,2}(\d+(?:\.\d+)*)\.?\*{0,2}\s*\|\s*\*{0,2}(.+?)(?:\s*\.{3,}|\*{0,2}\s*Error!\s*Bookmark)",
    re.IGNORECASE,
)
_TABLE_TOC_PLAIN_RE = re.compile(
    r"^\|\s*\|\s*\*{0,2}(.+?)\s*\.{3,}\s*([ivxlcdm]+|\d+)\*{0,2}\s*\|",
    re.IGNORECASE,
)
_LINE_TOC_RE = re.compile(
    r"^(?:[-*+]\s+)?\*{0,2}(?:(chapter|chương|part|phần)\s+)?(\d+(?:\.\d+)*)?\.?\s*\*{0,2}"
    r"(.+?)\s*(?:\.{3,}|\s{2,})\s*(?:([ivxlcdm]+|\d+)|Error!\s*Bookmark not defined)\*{0,2}\s*$",
    re.IGNORECASE,
)

_PREPROCESSOR_RE = re.compile(
    r"^#\s*(?:include|define|ifdef|ifndef|endif|pragma|undef|elif|else|error|warning|!)\b",
    re.IGNORECASE,
)
_CODE_PUNCT_RE = re.compile(r"(?:[;{}]|(?:\b\w+\s*=\s*[^=]))")

_BOILERPLATE_SUBHEADINGS = frozenset(
    {
        "problem",
        "solution",
        "discussion",
        "example",
        "examples",
        "exampleexplanation",
        "output",
        "syntax",
        "note",
        "notes",
        "tip",
        "tips",
        "seealso",
        "remark",
        "remarks",
        "vidu",
        "ketqua",
        "luuy",
        "cuphap",
        "ghichu",
    }
)


@dataclass(frozen=True)
class OutlineEntry:
    """A single entry from a PDF outline or parsed text Table of Contents."""

    level: int
    title: str
    page: int | None = None
    number: str | None = None


@dataclass(frozen=True)
class StructurePlan:
    """Routing decision and extracted structural cues for a single document."""

    strategy: StrategyName
    entries: tuple[OutlineEntry, ...] = ()
    toc_pages: frozenset[int] = frozenset()
    toc_lines: frozenset[int] = frozenset()
    matched_entries: int = 0
    reason: str = ""


def clean_heading_title(text: str) -> str:
    """Clean raw heading/outline title for display in section_path."""
    return strip_emphasis((text or "").replace("\u00a0", " ")).strip()


# Structure matching normalizes the same body lines and entry titles many times.
@lru_cache(maxsize=16384)
def normalize_title(text: str) -> str:
    """Normalize a heading or ToC title for accent- and punctuation-insensitive matching."""
    cleaned = clean_heading_title(text).replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFKD", cleaned)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"[^a-z0-9]+", "", stripped.lower())


def is_code_like_heading(line: str) -> bool:
    """Return True if a `#`-prefixed line looks like code/preprocessor rather than a heading."""
    stripped = line.strip()
    if not stripped.startswith("#"):
        return False
    if _PREPROCESSOR_RE.match(stripped):
        return True
    if not (match := HEADING_LINE.match(stripped)):
        return True
    body = match.group(2).strip()
    return (
        not body
        or (body.startswith("`") and body.endswith("`"))
        or bool(_CODE_PUNCT_RE.search(body))
    )


def is_boilerplate_subheading(title: str) -> bool:
    """Return True for repetitive intra-recipe sub-headings (Problem/Solution/Output/etc.)."""
    return normalize_title(title) in _BOILERPLATE_SUBHEADINGS


def _count_pages(lines: list[str]) -> int:
    max_page = seq = 0
    for line in lines:
        if m := _PAGE_TAG_RE.match(line):
            if m.group(2):
                max_page = max(max_page, int(m.group(2)))
            else:
                seq += 1
    return max(max_page, seq + (1 if seq else 0))


def _level_from_num(number: str | None) -> int:
    return min(max(len([p for p in (number or "").strip(".").split(".") if p]), 1), 4)


def _int_or_none(token: str | None) -> int | None:
    return int(token) if token and token.isdigit() else None


def _parse_text_toc(
    lines: list[str], non_fenced: list[bool]
) -> tuple[list[OutlineEntry], set[int]]:
    """Locate a Table of Contents block near the start of a document and extract its entries."""
    if not lines:
        return [], set()

    scan_limit = min(len(lines), max(600, int(len(lines) * 0.45)), 1200)
    toc_header_idx = next(
        (i for i in range(scan_limit) if non_fenced[i] and _TOC_HEADER_RE.match(lines[i].strip())),
        None,
    )

    # 1. Table-style ToC rows with dot leaders or Word bookmark errors.
    search_start = toc_header_idx or 0
    entries: list[OutlineEntry] = []
    toc_lines = set() if toc_header_idx is None else {toc_header_idx}
    gap = 0
    for i in range(search_start, scan_limit):
        ln = lines[i].strip()
        if not non_fenced[i] or not ln or _PAGE_TAG_RE.match(ln):
            continue
        if ln.startswith("|") and _TABLE_TOC_END.search(ln):
            toc_lines.add(i)
            gap = 0
            if m_num := _TABLE_TOC_NUM_RE.match(ln):
                num, raw_t = m_num.group(1), m_num.group(2)
                title = clean_heading_title(raw_t.rstrip(". "))
                if title and normalize_title(title) not in _TOC_TITLE_NORMS:
                    pm = re.search(r"(\d+)\*{0,2}\s*\|$", ln)
                    entries.append(
                        OutlineEntry(
                            _level_from_num(num),
                            f"{num}. {title}",
                            _int_or_none(pm and pm.group(1)),
                            num,
                        )
                    )
            elif m_plain := _TABLE_TOC_PLAIN_RE.match(ln):
                title = clean_heading_title(m_plain.group(1).rstrip(". "))
                if title and normalize_title(title) not in _TOC_TITLE_NORMS:
                    entries.append(OutlineEntry(1, title, _int_or_none(m_plain.group(2))))
        elif i - 1 in toc_lines and re.fullmatch(r"\|[|: \t-]+", ln):
            toc_lines.add(i)
        elif entries:
            gap += 1
            if gap >= 6 or HEADING_LINE.match(ln):
                break
    if len(entries) >= 3 or (entries and toc_header_idx is not None):
        return entries, toc_lines

    # 2. Plain-text ToC lines following an explicit ToC heading.
    if toc_header_idx is not None:
        entries, toc_lines, gap = [], {toc_header_idx}, 0
        for i in range(toc_header_idx + 1, scan_limit):
            if not non_fenced[i] or not (ln := lines[i].strip()) or _PAGE_TAG_RE.match(ln):
                continue
            if m_line := _LINE_TOC_RE.match(ln):
                prefix, num, raw_t, page_tok = m_line.groups()
                title = clean_heading_title(raw_t.rstrip(". "))
                if len(title) >= 2 and normalize_title(title) not in _TOC_TITLE_NORMS:
                    display = (
                        f"{prefix.title()} {num}: {title}"
                        if prefix and num
                        else (f"{num}. {title}" if num else title)
                    )
                    entries.append(
                        OutlineEntry(_level_from_num(num), display, _int_or_none(page_tok), num)
                    )
                    toc_lines.add(i)
                    gap = 0
                    continue
            gap += 1
            if entries and gap >= 6:
                break
        if entries:
            return entries, toc_lines

    return [], set()


@lru_cache(maxsize=4096)
def _number_pattern(number: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\d){re.escape(number)}(?!\d)")


@lru_cache(maxsize=16384)
def _heading_candidate(line: str) -> tuple[str, str] | None:
    """Return a body line's heading text and normalized form, or None if it cannot be a heading."""
    stripped = line.strip()
    if (
        not stripped
        or len(stripped) > 180
        or stripped.startswith("|")
        or _PAGE_TAG_RE.match(stripped)
    ):
        return None
    candidate = re.sub(r"^#{1,6}\s+", "", stripped)
    return candidate, normalize_title(candidate)


@lru_cache(maxsize=4096)
def _entry_norms(title: str) -> tuple[str, str]:
    """Return normalized full and number-stripped forms of an outline or contents title."""
    return normalize_title(title), normalize_title(re.sub(r"^\d+(?:\.\d+)*\.?\s+", "", title))


def _entry_matches_candidate(entry: OutlineEntry, candidate: str, line_norm: str) -> bool:
    if entry.number and (
        entry.number not in candidate or not _number_pattern(entry.number).search(candidate)
    ):
        return False

    full_norm, title_norm = _entry_norms(entry.title)
    if len(title_norm) < 4:
        return line_norm == full_norm
    return title_norm in line_norm and (
        len(title_norm) / len(line_norm) >= 0.45 or line_norm == full_norm
    )


def entry_matches_line(entry: OutlineEntry, line: str) -> bool:
    """Return True if a body line represents the heading for ``entry``."""
    if not (heading := _heading_candidate(line)):
        return False
    candidate, line_norm = heading
    return bool(line_norm) and _entry_matches_candidate(entry, candidate, line_norm)


def _count_body_matches(
    entries: list[OutlineEntry],
    lines: list[str],
    non_fenced: list[bool],
    toc_lines: set[int],
) -> tuple[int, int]:
    cursor = max(toc_lines, default=-1) + 1
    body_candidates = [
        (candidate, line_norm)
        for i in range(cursor, len(lines))
        if non_fenced[i] and (heading := _heading_candidate(lines[i])) and (line_norm := heading[1])
        for candidate in (heading[0],)
    ]
    pos = matched = streak = 0
    broken = False
    for entry in entries:
        hit = next(
            (
                idx
                for idx in range(pos, len(body_candidates))
                if _entry_matches_candidate(entry, body_candidates[idx][0], body_candidates[idx][1])
            ),
            None,
        )
        if hit is not None:
            matched += 1
            pos = hit + 1
        if entry.number:
            if hit is not None and not broken:
                streak += 1
            elif hit is None:
                broken = True
    return matched, streak


def _detect_outline_plan(raw_outline: Any, total_pages: int) -> StructurePlan | None:
    if not isinstance(raw_outline, list) or len(raw_outline) < 3:
        return None

    entries: list[OutlineEntry] = []
    for row in raw_outline:
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            continue
        try:
            level, title, page = int(row[0]), clean_heading_title(str(row[1])), int(row[2])
        except (TypeError, ValueError):
            continue
        if title and level >= 1 and 1 <= page <= (total_pages or page):
            num_m = re.match(r"^(?:Chapter\s+)?(\d+(?:\.\d+)*)\b", title, re.IGNORECASE)
            entries.append(OutlineEntry(level, title, page, num_m and num_m.group(1)))

    if len(entries) < 3:
        return None

    toc_pages: set[int] = set()
    for i, entry in enumerate(entries):
        if (
            entry.level == 1
            and normalize_title(entry.title) in _TOC_TITLE_NORMS
            and entry.page is not None
        ):
            next_p = next(
                (
                    e.page
                    for e in entries[i + 1 :]
                    if e.page is not None and normalize_title(e.title) not in _TOC_TITLE_NORMS
                ),
                entry.page + 1,
            )
            toc_pages.update(range(entry.page, max(next_p, entry.page)))

    content = [e for e in entries if normalize_title(e.title) not in _TOC_TITLE_NORMS]
    pages = {e.page for e in content if e.page is not None}
    if len(content) < 2 or len(pages) < 2:
        return None

    return StructurePlan(
        strategy="outline",
        entries=tuple(content),
        toc_pages=frozenset(toc_pages),
        matched_entries=len(content),
        reason=f"native outline with {len(content)} entries across {len(pages)} pages",
    )


def detect_structure(markdown: str, metadata: Mapping[str, Any] | None = None) -> StructurePlan:
    """Select the most appropriate deterministic chunking strategy for a document."""
    meta = metadata or {}
    doc_type = str(meta.get("type") or meta.get("file_type") or "").lower().lstrip(".")
    if doc_type in {"pptx", "ppt", "excel", "xlsx", "xls"} or "<!-- Slide number:" in markdown:
        return StructurePlan(
            strategy="passthrough", reason=f"specialized type={doc_type or 'slide'}"
        )

    lines = markdown.splitlines()
    non_fenced = list(outside_fences(lines))
    total_pages = _count_pages(lines)

    if plan := _detect_outline_plan(meta.get("outline"), total_pages):
        return plan

    toc_entries, toc_lines = _parse_text_toc(lines, non_fenced)
    if toc_entries:
        matched, streak = _count_body_matches(toc_entries, lines, non_fenced, toc_lines)
        in_range = [
            e for e in toc_entries if not e.page or not total_pages or e.page <= total_pages
        ]
        if matched >= 3 and (matched / max(len(in_range), 1) >= 0.4 or streak >= 3):
            return StructurePlan(
                strategy="toc_text",
                entries=tuple(toc_entries),
                toc_lines=frozenset(toc_lines),
                matched_entries=matched,
                reason=f"text ToC with {len(toc_entries)} entries ({matched} matched in body)",
            )

    valid_headings = sum(
        1
        for i, ln in enumerate(lines)
        if i not in toc_lines
        and non_fenced[i]
        and HEADING_LINE.match(ln.strip())
        and not is_code_like_heading(ln)
    )
    if valid_headings >= 2:
        return StructurePlan(
            strategy="header",
            toc_lines=frozenset(toc_lines),
            matched_entries=valid_headings,
            reason=f"{valid_headings} valid markdown headings",
        )

    return StructurePlan(
        strategy="flat",
        toc_lines=frozenset(toc_lines),
        reason="no outline, ToC, or sufficient headings",
    )
