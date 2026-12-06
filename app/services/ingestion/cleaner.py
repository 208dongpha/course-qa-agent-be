"""Markdown cleaner for ingestion pipelines.

Normalizes Markdown extracted from PDF, Word, PowerPoint, and text loaders before
chunking and embedding. Headings get standard spacing and inline emphasis is
stripped from heading text only; body emphasis is preserved. Code, math, and
HTML comments (locators such as `<!-- Slide number: 1 -->` or `<!-- page break -->`)
are protected and restored untouched.
"""

import re
import unicodedata
from collections import Counter

from app.services.ingestion.fences import fence_after, outside_fences

# Blocks that must never be modified during text normalization.
# A single alternation ensures a single pass: the leftmost match wins,
# so "$" inside code or backticks inside HTML comments are never misread.
_FENCED_BLOCK = re.compile(
    r"^[ \t]*(?:"
    r"(?P<ticks>`{3,})[^`\n]*\n[\s\S]*?^[ \t]*(?P=ticks)`*"
    r"|(?P<tildes>~{3,})[^\n]*\n[\s\S]*?^[ \t]*(?P=tildes)~*"
    r")[ \t]*$",
    re.MULTILINE,
)
_PROTECTED = re.compile(
    _FENCED_BLOCK.pattern + r"""
    | `[^`\n]+`                                  # Inline code
    | <!--[\s\S]*?-->                            # HTML comments / locator tags
    | \$\$[\s\S]*?\$\$                           # Block math
    | \$(?=\S)[^$\n]*?(?<=\S)\$(?!\d)            # Inline math (excludes currency like "$5 and $10")
    """,
    re.VERBOSE | re.MULTILINE,
)
_PLACEHOLDER = re.compile(r"\x00(\d+)\x00")

# Standalone lines that represent only a page number:
# e.g., "Page 3", "Trang 3/10", "- 12 -", "12".
_PAGE_NUMBER = re.compile(
    r"""^[ \t]*(?:
        [-–—_]*[ \t]*(?:page|trang)[ \t]*\d+(?:[ \t]*(?:of|/)[ \t]*\d+)?[ \t]*[-–—_]*
      | [-–—_]+[ \t]*\d+[ \t]*[-–—_]+
      | [ivxlcdm]{1,8}
      | \d{1,4}
    )[ \t]*$\n?""",
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)

# Soft hyphenation break: "infor-\nmation" -> "information".
# Requires letters on both sides, a single line break, and ensures the next word
# does not start with an uppercase ASCII letter to avoid joining proper nouns or abbreviations
# (e.g. keeps "COVID-\n19" and "Bà Rịa-\nVũng Tàu" separate).
_HYPHEN_BREAK = re.compile(r"(?<=[^\W\d_])-[ \t]*\n[ \t]*(?=[^\W\d_A-Z])")

# Soft-wrapped sentences: line ends with a letter, digit, or comma, and the next line
# starts with a lowercase letter. Headings, list items, quotes, and table rows are preserved.
_LINE_WRAP = re.compile(
    r"^(?![ \t]*(?:#|[-*+>|]|\d+[.)][ \t]))(.*[\w,])\n(?=[^\W\d_A-Z])",
    re.MULTILINE,
)

_HEADING = re.compile(r"^(#{1,6})(?=[^\s#])", re.MULTILINE)  # Standardizes "##Title" -> "## Title"
_HEADING_LINE = re.compile(r"^(#{1,6}[ \t]+)(.*)$", re.MULTILINE)

# Inline HTML formatting tags safe to strip from headings only.
# Generic type markers such as "<T>" or "<p>" are intentionally excluded.
_HTML_INLINE_TAG = re.compile(
    r"</?(?:u|b|i|em|strong|span|font|sup|sub)(?:\s[^<>]*)?>",
    re.IGNORECASE,
)

# Inline emphasis inside headings only. Underscores inside words (snake_case_name) are kept.
_EMPHASIS_PATTERNS = (
    re.compile(r"\*\*(.+?)\*\*"),
    re.compile(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])"),
    re.compile(r"(?<!\w)__(.+?)__(?!\w)"),
    re.compile(r"(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)"),
    re.compile(r"~~(.+?)~~"),
)

_NUMBERED_PAGE = re.compile(
    r"(^[ \t]*<!--\s*Page number:\s*\d+\s*-->[ \t]*$)", re.IGNORECASE | re.MULTILINE
)
_PAGE_BREAK = re.compile(r"(^[ \t]*<!--\s*page break\s*-->[ \t]*$)", re.IGNORECASE | re.MULTILINE)
_TRAILING_WS = re.compile(r"[ \t]+$", re.MULTILINE)
_BLANK_LINES = re.compile(r"\n{3,}")


def _balance_fences_in_page(page_text: str) -> str:
    """Close any fenced code block left open at a page boundary."""
    if "```" not in page_text and "~~~" not in page_text:
        return page_text
    open_fence: str | None = None
    for line in page_text.splitlines():
        open_fence = fence_after(line, open_fence)
    if open_fence is None:
        return page_text
    return f"{page_text}{'' if page_text.endswith('\n') else '\n'}{open_fence}\n"


_CAPTION_EDGE_RE = re.compile(r"^\*{0,2}(?:table|figure|bảng|hình)\s+\d+", re.IGNORECASE)
_BOLD_PIPE_MARGIN_RE = re.compile(
    r"^\*\*(?:[^*|]{1,120}\s+\|\s+\d{1,4}|\d{1,4}\s+\|\s+[^*|]{1,120})\*\*$"
)
_BOLD_BULLET_MARGIN_RE = re.compile(
    r"^\*\*\d+(?:\.\d+)*\s+•\s+[^*]{1,100}\s+\d{1,4}\*\*$"
)
# Section running headers without a pipe separator, e.g. "**1.2  Bravo 2**".
# The two-or-more spaces after the section number keep prose such as
# "**Chapter 1 opens here**" from being treated as a page margin.
_BOLD_SECTION_MARGIN_RE = re.compile(
    r"^\*\*\d+(?:\.\d+)*\s{2,}[^*|]{1,120}\s+\d{1,4}\*\*$"
)


def _running_edge_key(line: str) -> str:
    """Normalize variable page numbers in non-prose edge lines (headers/footers/fractions)."""
    if line.startswith(("**", "https://", "http://")) or re.fullmatch(r"\d+\s*/\s*\d+", line):
        return re.sub(r"\d+", "<N>", line)
    return line


def _running_edge_template(line: str) -> str | None:
    """Return a template token for recurring bold running headers that vary by section title."""
    if not (line.startswith("**") and line.endswith("**")):
        return None
    if _BOLD_PIPE_MARGIN_RE.fullmatch(line):
        return "<BOLD_PIPE_MARGIN>"
    if _BOLD_BULLET_MARGIN_RE.fullmatch(line):
        return "<BOLD_BULLET_MARGIN>"
    if _BOLD_SECTION_MARGIN_RE.fullmatch(line):
        return "<BOLD_SECTION_MARGIN>"
    return None


def _is_edge_candidate(line: str) -> bool:
    return (
        bool(line)
        and len(line) <= 160
        and not line.startswith(("#", "|", "```", "~~~", "-", "* ", "<!--"))
        and not _CAPTION_EDGE_RE.match(line)
    )


def _clean_page_edges(text: str) -> str:
    """Balance physical pages and remove repeated margins without changing code."""
    if "<!--" not in text:
        return text
    parts = _NUMBERED_PAGE.split(text)
    if len(parts) == 1:
        # Word uses anonymous breaks. A complete fenced example can quote one literally.
        protected, blocks = _protect(text, _FENCED_BLOCK)
        parts = [_restore(part, blocks) for part in _PAGE_BREAK.split(protected)]
    if len(parts) == 1:
        return text

    page_indices = list(range(2 if not parts[0].strip() else 0, len(parts), 2))
    for index in page_indices:
        parts[index] = _balance_fences_in_page(parts[index])
    if len(page_indices) < 3 or "<!-- Slide number:" in text:
        return "".join(parts)

    edges = {}
    counts: Counter[str] = Counter()
    template_offsets: dict[str, Counter[int]] = {}
    for index in page_indices:
        page_text = parts[index]
        lines = page_text.splitlines(keepends=True)
        nonempty = [i for i, line in enumerate(lines) if line.strip()]
        positions = set(nonempty[:2] + nonempty[-2:])
        if "```" in page_text or "~~~" in page_text:
            candidates = {
                i: (
                    _running_edge_key(stripped),
                    _running_edge_template(stripped),
                )
                for i, outside in enumerate(outside_fences(lines))
                if outside and i in positions and _is_edge_candidate(stripped := lines[i].strip())
            }
        else:
            candidates = {
                i: (
                    _running_edge_key(stripped),
                    _running_edge_template(stripped),
                )
                for i in positions
                if _is_edge_candidate(stripped := lines[i].strip())
            }
        edges[index] = (lines, candidates)
        counts.update({key for key, _ in candidates.values()})
        page_match = re.search(r"Page number:\s*(\d+)", parts[index - 1], re.IGNORECASE) if index > 0 else None
        for line_index, (_, tmpl) in candidates.items():
            if tmpl is None:
                continue
            if page_match is not None:
                # The first number in a section header is the section number
                # ("1.2"), not the page. Test every number so the page token
                # yields the same offset on every page.
                page_number = int(page_match.group(1))
                for token in re.findall(r"\d+", lines[line_index]):
                    offset = int(token) - page_number
                    template_offsets.setdefault(tmpl, Counter())[offset] += 1

    n_pages = len(page_indices)
    repeated = set()
    for key, hits in counts.items():
        common_margin = n_pages >= 5 and hits * 2 >= n_pages
        # Printed chapter headers and alternating imprints may recur on fewer than half the pages.
        chapter_margin = (
            n_pages >= 10
            and hits >= 4
            and len(key) <= 75
            and re.fullmatch(r"\*\*.*(?:<N>|•).*\*\*", key)
        )
        imprint = (
            n_pages >= 5
            and hits >= max(4, int(n_pages * 0.45))
            and key.startswith("**")
            and key.endswith("**")
        )
        print_footer = (
            hits >= 3
            and hits * 2 >= n_pages
            and (key.startswith(("http://", "https://")) or re.fullmatch(r"<N>\s*/\s*<N>", key))
        )
        if common_margin or chapter_margin or imprint or print_footer:
            repeated.add(key)

    repeated_templates = {
        tmpl
        for tmpl, offsets in template_offsets.items()
        if n_pages >= 10 and max(offsets.values(), default=0) >= 5
    }

    for index, (lines, candidates) in edges.items():
        for i, (key, tmpl) in candidates.items():
            if key in repeated or tmpl in repeated_templates:
                lines[i] = ""
        parts[index] = "".join(lines)
    return "".join(parts)


def strip_emphasis(text: str) -> str:
    """Remove inline HTML formatting and Markdown emphasis, then collapse whitespace."""
    text = _HTML_INLINE_TAG.sub("", text)
    for pattern in _EMPHASIS_PATTERNS:
        text = pattern.sub(r"\1", text)
    return " ".join(text.split())


_strip_emphasis = strip_emphasis


def _clean_heading_line(match: re.Match) -> str:
    """Normalize the text of a single Markdown heading."""
    return f"{match.group(1)}{strip_emphasis(match.group(2))}"


def _protect(text: str, pattern: re.Pattern = _PROTECTED) -> tuple[str, list[str]]:
    """Replace protected code, math, and locator blocks with NUL-delimited placeholders."""
    blocks: list[str] = []

    def stash(match: re.Match) -> str:
        blocks.append(match[0])
        return f"\x00{len(blocks) - 1}\x00"

    return pattern.sub(stash, text), blocks


def _restore(text: str, blocks: list[str]) -> str:
    """Restore all protected blocks back to their original text in a single pass."""
    return _PLACEHOLDER.sub(lambda m: blocks[int(m[1])], text) if blocks else text


def clean_markdown(
    markdown_text: str,
    watermarks: list[str] | None = None,
    rejoin_line_wraps: bool = False,
) -> str:
    """Clean and standardize raw Markdown extracted from any document loader.

    Pipeline:
    1. Line-ending normalization (CRLF/CR -> LF) and NUL-byte stripping.
    2. Protection of sensitive blocks (code fences, inline code, HTML locators, math).
    3. Invisible character cleanup and Unicode NFC normalization (essential for Vietnamese diacritics).
    4. Stripping of isolated page numbers and custom watermark lines.
    5. Repair of soft-hyphenated words and optional rejoining of soft line wraps.
    6. Markdown syntax standardization (heading spacing, heading emphasis, trailing whitespace,
       blank line collapse).
    7. Single-pass restoration of protected blocks.

    Args:
        markdown_text: Raw Markdown string extracted from PDF, Word, PPTX, Excel, or Text loader.
        watermarks: Optional list of exact watermark lines (case-insensitive) to strip.
        rejoin_line_wraps: If True, merges hard line breaks inside ongoing sentences.
            Defaults to False so bullet points, slide lines, and poetry remain intact.

    Returns:
        Cleaned, normalized Markdown string ready for semantic chunking and embedding.
    """
    if not markdown_text or not markdown_text.strip():
        return ""

    # 1. Normalize line endings; strip NULs to safely use \x00 as placeholder delimiter.
    text = markdown_text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")

    # 1b. Balance page-split code fences and strip repeated running page headers
    # before `_protect()` replaces locator tags with placeholders.
    text = _clean_page_edges(text)

    # 2. Protect code blocks, math expressions, and HTML comment locators.
    text, blocks = _protect(text)

    # 3. Clean control characters and normalize Unicode to NFC format.
    text = unicodedata.normalize(
        "NFC", text.replace("\u00a0", " ").replace("\u200b", "").replace("\ufeff", "")
    )

    # 4. Remove standalone page number artifacts and watermarks.
    text = _PAGE_NUMBER.sub("", text)
    if watermarks:
        valid_watermarks = [w.strip() for w in watermarks if w and w.strip()]
        if valid_watermarks:
            alternatives = "|".join(map(re.escape, valid_watermarks))
            text = re.sub(
                rf"^[ \t]*(?:{alternatives})[ \t]*$\n?",
                "",
                text,
                flags=re.IGNORECASE | re.MULTILINE,
            )

    # 5. Fix hyphenation breaks and optionally rejoin wrapped sentence lines.
    text = _HYPHEN_BREAK.sub("", text)
    if rejoin_line_wraps:
        text = _LINE_WRAP.sub(r"\1 ", text)

    # 6. Normalize Markdown syntax (heading spacing/emphasis, trailing whitespace, newlines).
    text = _HEADING.sub(r"\1 ", text)
    text = _HEADING_LINE.sub(_clean_heading_line, text)
    text = _TRAILING_WS.sub("", text)
    text = _BLANK_LINES.sub("\n\n", text).strip()

    # 7. Restore all protected blocks untouched.
    return _restore(text, blocks)


# Backwards compatibility alias for existing loader integrations
clean_marker_markdown = clean_markdown

__all__ = ["clean_markdown", "clean_marker_markdown", "strip_emphasis"]
