"""Shared Markdown fence boundaries for normalization, chunking, and citations."""

import re
from collections.abc import Iterable, Iterator

FENCE_LINE = re.compile(r"^(`{3,}|~{3,})(.*)$")


def fence_after(line: str, active: str | None) -> str | None:
    """Track a matching fence character and minimum closing length."""
    stripped = line.strip()
    if not stripped or stripped[0] not in ("`", "~"):
        return active
    if match := FENCE_LINE.match(stripped):
        marker, suffix = match.groups()
        if active is None:
            if marker[0] != "`" or "`" not in suffix:
                return marker
        elif marker.startswith(active) and not suffix.strip():
            return None
    return active


def outside_fences(lines: Iterable[str]) -> Iterator[bool]:
    active = None
    for line in lines:
        previous = active
        active = fence_after(line, active)
        yield previous is None and active is None


def fenced_ranges(text: str) -> list[tuple[int, int]]:
    """Return character ranges including delimiters, extending an open fence to EOF."""
    if "```" not in text and "~~~" not in text:
        return []
    ranges = []
    active = None
    start = offset = 0
    for line in text.splitlines(keepends=True):
        previous = active
        active = fence_after(line, active)
        if previous is None and active is not None:
            start = offset
        offset += len(line)
        if previous is not None and active is None:
            ranges.append((start, offset))
    if active is not None:
        ranges.append((start, offset))
    return ranges
