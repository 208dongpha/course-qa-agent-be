"""Dynamic, course-agnostic Content Gap synthesis (AI-91).

Distills raw student tickets and web-fallback chat inquiries into:
1. Per-syllabus-unit material coverage vs. web fallback metrics (left chart).
2. Concise, English-normalized gap issues with tailored, actionable Proposed
   Resolutions (table + active ticket category breakdown).

Design guarantees:
- Zero course-specific hardcoding (works for Python, AI, C++, Data Science, etc.).
- Strict trivial-chat filtering (whole-message greetings only; never drops valid
  questions containing words like "python" or substrings like "hi").
- Real syllabus units loaded from the class's published (or draft) syllabus.
- Single batched LLM call via the Gemini failover gateway, with a deterministic
  fallback so unit tests and offline environments remain reliable.
"""

from __future__ import annotations

import json
import logging
import math
import re
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from sqlalchemy.orm import Session

from app.models.document import Document, SyllabusDraftUnit, SyllabusUnit
from app.models.ticket import Ticket
from app.models.user import User
from app.schemas.content_gap import ContentGapUnitMetric, GapTicketRef, SynthesizedGapIssue
from app.services.document_service import STATUS_INDEXED
from app.services.llm import gateway
from app.services.llm.provider import get_llm_model

logger = logging.getLogger(__name__)

CategoryKey = Literal[
    "materials",
    "exercises",
    "theory",
    "debugging",
    "telemetry",
    "enrichment",
    "others",
]
PriorityLevel = Literal["High", "Medium", "Low", "Info"]

CATEGORY_LABELS: dict[CategoryKey, str] = {
    "materials": "Lecture Notes",
    "exercises": "Code & Practice",
    "theory": "Theory & Concepts",
    "debugging": "Errors & Debugging",
    "telemetry": "Web Search Telemetry",
    "enrichment": "Extended Knowledge",
    "others": "Others",
}

_CATEGORY_ALIASES: dict[str, CategoryKey] = {
    "materials": "materials",
    "lecture notes": "materials",
    "lecture notes & materials": "materials",
    "lecture notes & slides": "materials",
    "exercises": "exercises",
    "code & practice": "exercises",
    "practice": "exercises",
    "theory": "theory",
    "theory & concepts": "theory",
    "concepts": "theory",
    "debugging": "debugging",
    "errors & debugging": "debugging",
    "error": "debugging",
    "telemetry": "telemetry",
    "web search telemetry": "telemetry",
    "enrichment": "enrichment",
    "extended knowledge": "enrichment",
    "others": "others",
    "other": "others",
}

_PRIORITY_ORDER: dict[PriorityLevel, int] = {
    "High": 0,
    "Medium": 1,
    "Low": 2,
    "Info": 3,
}

# Only filter pure greetings or meaningless 1-word test pings.
# Anchored to the full string so words like "hiểu", "khi", "which", or "python"
# are NEVER accidentally dropped.
_TRIVIAL_CHAT_RE = re.compile(
    r"^\s*(?:"
    r"hi|hello|hey|yo|alo|xin\s*ch[aà]o|xxin\s*chao|"
    r"ch[aà]o(?:\s+(?:b[aạ]n|th[aầ]y|c[oô]|m[oọ]i\s+ng[uư][oờ]i))?|"
    r"test(?:ing)?|ping|ok(?:ay)?|thanks?|thank\s+you|c[aả]m\s*[oơ]n|bye|goodbye"
    r")[!?.~\s]*$",
    re.IGNORECASE,
)

# Canonical external programming languages & off-syllabus ecosystems.
# Any language/ecosystem mentioned in the course name or syllabus units is
# treated as IN-SCOPE automatically (so e.g. Python is in-scope for a Python
# course, while Python/Java/Go/Rust are out-of-scope for a C++ course).
_LANGUAGE_OR_ECOSYSTEM_PATTERNS: dict[str, re.Pattern[str]] = {
    "python": re.compile(r"\bpython\b", re.IGNORECASE),
    "cpp": re.compile(r"(?:c\+\+|\bcpp\b)", re.IGNORECASE),
    "java": re.compile(r"\bjava\b", re.IGNORECASE),
    "javascript": re.compile(r"\b(?:javascript|node\.?js|react|angular|vue\.?js)\b", re.IGNORECASE),
    "typescript": re.compile(r"\btypescript\b", re.IGNORECASE),
    "csharp": re.compile(r"(?:c#|\bcsharp\b|\.net\b)", re.IGNORECASE),
    "rust": re.compile(r"\brust\b", re.IGNORECASE),
    "golang": re.compile(r"(?:\bgolang\b|\bGo\b)"),
    "php": re.compile(r"\bphp\b", re.IGNORECASE),
    "ruby": re.compile(r"\bruby\b", re.IGNORECASE),
    "swift": re.compile(r"\bswift\b", re.IGNORECASE),
    "kotlin": re.compile(r"\bkotlin\b", re.IGNORECASE),
    "lua": re.compile(r"\blua\b", re.IGNORECASE),
    "graphics_game": re.compile(
        r"\b(?:vulkan|opengl|directx|unreal\s+engine|unity\s+engine|hack\s*game)\b",
        re.IGNORECASE,
    ),
}

# Generic cross-language comparison phrases that do not name a specific external
# language (e.g. "compared to higher-level languages", "so với ngôn ngữ khác").
_GENERIC_CROSS_LANGUAGE_RE = re.compile(
    r"(?:"
    r"higher[-\s]level\s+languages?|"
    r"other\s+(?:programming\s+)?languages?|"
    r"managed\s+languages?|"
    r"garbage[-\s]collected\s+languages?|"
    r"interpreted\s+languages?|"
    r"ng[oô]n\s+ng[uữ]\s+(?:l[aậ]p\s+tr[iì]nh\s+|b[aậ]c\s+cao\s+)?kh[aá]c"
    r")",
    re.IGNORECASE,
)

# Pure meta/file-browsing inquiries asking to summarize an uploaded syllabus/file
# rather than asking a conceptual or technical course question.
_META_FILE_INQUIRY_RE = re.compile(
    r"(?:contents?\s+(?:in|of)\s+['\"][^'\"]+\.(?:xlsx|xls|pdf|docx|pptx|csv)['\"]|"
    r"what(?:'s|\s+is)\s+in\s+['\"][^'\"]+syllabus[^'\"]*['\"])",
    re.IGNORECASE,
)

_EXPLICIT_UNIT_RE = re.compile(
    r"\b(?:unit|module|ch[uươ]ơng|tu[aầ]n)\s*#?\s*(\d{1,2})\b",
    re.IGNORECASE,
)

_CONVERSATIONAL_PREFIX_RE = re.compile(
    r"^(?:"
    r"th[aầ]y\s*/?\s*c[oô]\s+cho\s+(?:em|nh[oó]m\s+em|m[iì]nh)\s+h[oỏ]i\s+|"
    r"cho\s+(?:em|m[iì]nh)\s+h[oỏ]i\s+|"
    r"h[aã]y\s+(?:gi[aả]i\s+th[ií]ch|cho\s+m[iì]nh|vi[eế]t|t[aạ]o)\s+|"
    r"can\s+you\s+(?:explain|give|write|provide|show|tell\s+me)\s+|"
    r"could\s+you\s+(?:explain|give|write|provide|show)\s+|"
    r"please\s+(?:explain|show|help\s+me\s+with)\s+"
    r")",
    re.IGNORECASE,
)

_STOP_WORDS = {
    "and",
    "the",
    "for",
    "with",
    "from",
    "that",
    "this",
    "into",
    "about",
    "what",
    "when",
    "where",
    "which",
    "how",
    "why",
    "are",
    "was",
    "were",
    "can",
    "does",
    "to",
    "in",
    "of",
    "on",
    "at",
    "by",
    "or",
    "an",
    "as",
    "is",
    "be",
    "về",
    "và",
    "các",
    "của",
    "cho",
    "là",
    "có",
    "không",
    "trong",
    "khi",
    "thì",
    "như",
    "thế",
    "nào",
    "một",
    "với",
    "để",
    "cách",
    "từ",
    "này",
    "được",
    "bị",
}


@dataclass(frozen=True)
class UnitDescriptor:
    """Lightweight representation of a class syllabus unit."""

    unit_number: int
    unit_label: str
    unit_title: str
    outline: str = ""


@dataclass(frozen=True)
class TicketRecord:
    """Active student ticket normalized for gap synthesis."""

    id: str
    student_id: str
    student_name: str
    status: str
    question: str
    explicit_category: CategoryKey | None
    document_ids: tuple[str, ...]
    unit_hint: UnitDescriptor | None


@dataclass(frozen=True)
class WebTurnRecord:
    """Web-fallback chat turn normalized for gap synthesis."""

    id: str
    user_id: str
    question: str
    document_ids: tuple[str, ...]
    unit_hint: UnitDescriptor | None
    answered_at: datetime | None = None


@dataclass(frozen=True)
class WebGapThresholds:
    """Dual-trigger thresholds for surfacing a web-only topic as an action item.

    Branch 1 (class-wide): scales with enrolled class size (dedup searches & distinct students).
    Branch 2 (individual deep struggle): fixed high-volume threshold with anti-spam guard
    (requires multiple distinct questions or multiple distinct days), capped at Low priority.
    """

    enrolled_students: int
    min_searches: int
    min_students: int
    medium_searches: int
    medium_students: int
    high_searches: int
    high_students: int
    individual_min_searches: int = 8
    individual_min_unique_questions: int = 4
    individual_min_active_days: int = 3


@dataclass(frozen=True)
class WebTopicStats:
    """Aggregated telemetry statistics for a consolidated web-search topic."""

    raw_count: int
    dedup_count: int
    student_count: int
    unique_questions: int
    active_days: int


def compute_web_gap_thresholds(enrolled_students: int = 0) -> WebGapThresholds:
    """Scale multi-student web-search gap thresholds dynamically by enrolled class size.

    Branch 1 (multi-student): small classes enforce a noise-resistant floor
    (>=5 deduplicated student-day searches AND >=3 distinct students); larger
    cohorts scale proportionally (15% deduplicated searches & 10% distinct students).
    Branch 2 (high-volume individual): fixed >=8 searches with >=4 distinct
    questions OR >=3 distinct days (anti-spam), capped at Low priority.
    """

    enrolled = max(0, int(enrolled_students or 0))
    min_searches = max(5, math.ceil(0.15 * enrolled))
    min_students = max(3, math.ceil(0.10 * enrolled))
    medium_searches = max(8, math.ceil(0.25 * enrolled))
    medium_students = max(5, math.ceil(0.15 * enrolled))
    high_searches = max(12, math.ceil(0.35 * enrolled))
    high_students = max(8, math.ceil(0.25 * enrolled))
    return WebGapThresholds(
        enrolled_students=enrolled,
        min_searches=min_searches,
        min_students=min_students,
        medium_searches=medium_searches,
        medium_students=medium_students,
        high_searches=high_searches,
        high_students=high_students,
    )


def _compute_web_topic_stats(turns: list[WebTurnRecord]) -> WebTopicStats:
    """Compute raw, deduplicated student-day, distinct student, unique question, and day counts."""

    dedup_keys: set[tuple[str, str]] = set()
    distinct_students: set[str] = set()
    unique_questions: set[str] = set()
    active_days: set[str] = set()
    for turn in turns:
        user_key = (turn.user_id or "").strip() or f"anon:{turn.id}"
        date_key = (
            turn.answered_at.strftime("%Y-%m-%d")
            if turn.answered_at is not None
            else turn.id
        )
        dedup_keys.add((user_key, date_key))
        distinct_students.add(user_key)
        norm_q = re.sub(r"\s+", " ", (turn.question or "").strip().lower())
        if norm_q:
            unique_questions.add(norm_q)
        if turn.answered_at is not None:
            active_days.add(date_key)
    return WebTopicStats(
        raw_count=len(turns),
        dedup_count=len(dedup_keys),
        student_count=len(distinct_students),
        unique_questions=len(unique_questions),
        active_days=len(active_days),
    )


def _dedup_web_turn_metrics(turns: list[WebTurnRecord]) -> tuple[int, int]:
    """Return (deduplicated_student_day_count, distinct_student_count)."""

    stats = _compute_web_topic_stats(turns)
    return stats.dedup_count, stats.student_count


def _evaluate_web_gap_priority(
    stats: WebTopicStats,
    thresholds: WebGapThresholds,
) -> tuple[PriorityLevel, str, int] | None:
    """Return (priority, priority_reason, display_web_count) if a web topic qualifies.

    Supports two triggers:
    - Branch 1 (Multi-student class-scaled): dedup_count >= min_searches AND student_count >= min_students.
    - Branch 2 (High-volume persistent individual): raw_count >= 8 AND (unique_questions >= 4 OR active_days >= 3),
      capped at Low priority so single-student struggles never outrank class-wide gaps.
    """

    # Branch 1: Multi-student recurring curriculum gap (scales with class size)
    if stats.dedup_count >= thresholds.min_searches and stats.student_count >= thresholds.min_students:
        cohort_note = (
            f"class size {thresholds.enrolled_students}"
            if thresholds.enrolled_students > 0
            else "minimum cohort floor"
        )
        if stats.dedup_count >= thresholds.high_searches or stats.student_count >= thresholds.high_students:
            priority: PriorityLevel = "High"
            level_label = "High recurring web search gap"
        elif stats.dedup_count >= thresholds.medium_searches or stats.student_count >= thresholds.medium_students:
            priority = "Medium"
            level_label = "Moderate recurring web search gap"
        else:
            priority = "Low"
            level_label = "Recurring web search gap"

        reason = (
            f"{level_label}: {stats.dedup_count} deduplicated searches across "
            f"{stats.student_count} distinct students "
            f"(Threshold: ≥{thresholds.min_searches} searches & ≥{thresholds.min_students} students for {cohort_note})."
        )
        return priority, reason, stats.dedup_count

    # Branch 2: High-volume persistent individual / small-subset struggle (anti-spam guarded)
    if stats.raw_count >= thresholds.individual_min_searches and (
        stats.unique_questions >= thresholds.individual_min_unique_questions
        or stats.active_days >= thresholds.individual_min_active_days
    ):
        student_label = (
            "1 student"
            if stats.student_count == 1
            else f"{stats.student_count} students"
        )
        day_clause = (
            f" across {stats.active_days} days"
            if stats.active_days > 1
            else ""
        )
        reason = (
            f"High-volume persistent web search gap from {student_label}: "
            f"{stats.raw_count} searches ({stats.unique_questions} distinct "
            f"question{'s' if stats.unique_questions != 1 else ''}{day_clause}). "
            f"Early signal — monitor or add FAQ/worked example "
            f"(Individual threshold: ≥{thresholds.individual_min_searches} searches with "
            f"≥{thresholds.individual_min_unique_questions} distinct questions or "
            f"≥{thresholds.individual_min_active_days} active days)."
        )
        return "Low", reason, stats.raw_count

    return None


_GENERIC_TOPIC_TOKENS = {"unit", "module", "chapter", "week", "chương", "tuần", "bài", "phần"}


def _tokens_match_topic(tokens_a: set[str], tokens_b: set[str]) -> bool:
    """Return True when two inquiries share enough domain vocabulary to belong to one topic."""

    clean_a = {t for t in tokens_a if t not in _GENERIC_TOPIC_TOKENS and not t.isdigit()}
    clean_b = {t for t in tokens_b if t not in _GENERIC_TOPIC_TOKENS and not t.isdigit()}
    if not clean_a or not clean_b:
        return False
    shared = clean_a & clean_b
    if len(shared) >= 2:
        return True
    if len(shared) == 1:
        tok = next(iter(shared))
        union_size = len(clean_a | clean_b)
        if len(tok) >= 4 and union_size > 0 and (1 / union_size) >= 0.25:
            return True
    return False


def is_trivial_inquiry(text: str | None) -> bool:
    """Return True only for empty/tiny strings or pure greeting/ping messages."""

    cleaned = (text or "").strip()
    if len(cleaned) < 4:
        return True
    return bool(_TRIVIAL_CHAT_RE.match(cleaned))


def is_external_language_or_off_scope(
    question: str,
    course_name: str,
    units: list[UnitDescriptor],
) -> bool:
    """Return True when a query mentions a programming language/ecosystem outside this course's syllabus.

    Fully course-aware: languages present in ``course_name`` or any ``SyllabusUnit``
    title/outline are treated as in-scope for that class.
    """

    q_text = (question or "").strip()
    if not q_text:
        return False

    if _GENERIC_CROSS_LANGUAGE_RE.search(q_text):
        return True

    course_context = " ".join(
        [course_name or "", *[f"{u.unit_title} {u.outline}" for u in units]]
    )
    in_scope_langs = {
        lang
        for lang, pattern in _LANGUAGE_OR_ECOSYSTEM_PATTERNS.items()
        if pattern.search(course_context)
    }

    for lang, pattern in _LANGUAGE_OR_ECOSYSTEM_PATTERNS.items():
        if lang in in_scope_langs:
            continue
        if pattern.search(q_text):
            return True
    return False


def is_meta_file_inquiry(question: str) -> bool:
    """Return True for pure file/syllabus-spreadsheet listing prompts (not a content gap)."""

    return bool(_META_FILE_INQUIRY_RE.search((question or "").strip()))


def normalize_category_key(raw: str | None) -> CategoryKey | None:
    """Map an explicit ticket category key or display label to a canonical key."""

    if not raw:
        return None
    return _CATEGORY_ALIASES.get(raw.strip().lower())


def load_class_units(db: Session, class_id: uuid.UUID) -> list[UnitDescriptor]:
    """Load real syllabus units for the class (published first, draft fallback)."""

    published = (
        db.query(SyllabusUnit)
        .join(Document, SyllabusUnit.document_id == Document.id)
        .filter(SyllabusUnit.class_id == class_id, Document.status == STATUS_INDEXED)
        .order_by(SyllabusUnit.unit_number.asc())
        .all()
    )
    if published:
        return [
            UnitDescriptor(
                unit_number=int(u.unit_number),
                unit_label=f"Unit {int(u.unit_number)}",
                unit_title=(u.unit_title or f"Unit {int(u.unit_number)}").strip(),
                outline=" ".join(
                    part.strip()
                    for part in (u.topic_outline or "", u.description or "")
                    if part and part.strip()
                ),
            )
            for u in published
        ]

    # Fallback to latest draft syllabus if no syllabus has been published yet.
    latest_draft_doc = (
        db.query(SyllabusDraftUnit.syllabus_document_id)
        .filter(SyllabusDraftUnit.class_id == class_id)
        .order_by(SyllabusDraftUnit.created_at.desc())
        .first()
    )
    if latest_draft_doc is None:
        return []

    draft_units = (
        db.query(SyllabusDraftUnit)
        .filter(
            SyllabusDraftUnit.class_id == class_id,
            SyllabusDraftUnit.syllabus_document_id == latest_draft_doc[0],
        )
        .order_by(SyllabusDraftUnit.unit_number.asc())
        .all()
    )
    return [
        UnitDescriptor(
            unit_number=int(u.unit_number),
            unit_label=f"Unit {int(u.unit_number)}",
            unit_title=(u.unit_title or f"Unit {int(u.unit_number)}").strip(),
            outline=" ".join(
                part.strip()
                for part in (u.topic_outline or "", u.description or "")
                if part and part.strip()
            ),
        )
        for u in draft_units
    ]


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def load_unit_latest_material_times(db: Session, class_id: uuid.UUID) -> dict[int, datetime]:
    """Return latest indexed non-syllabus material timestamp per syllabus unit number."""

    rows = (
        db.query(Document.syllabus_unit_number, Document.created_at, Document.updated_at)
        .filter(
            Document.class_id == class_id,
            Document.status == STATUS_INDEXED,
            Document.is_syllabus.is_(False),
            Document.syllabus_unit_number.isnot(None),
        )
        .all()
    )
    latest_by_unit: dict[int, datetime] = {}
    for unit_num, created_at, updated_at in rows:
        if unit_num is None:
            continue
        candidates = [ts for ts in (created_at, updated_at) if ts is not None]
        if not candidates:
            continue
        doc_ts = max(_as_utc(ts) for ts in candidates)
        prev = latest_by_unit.get(int(unit_num))
        if prev is None or doc_ts > prev:
            latest_by_unit[int(unit_num)] = doc_ts
    return latest_by_unit


def _is_addressed_by_unit_material(
    turn: WebTurnRecord,
    unit: UnitDescriptor | None,
    unit_latest_material: dict[int, datetime],
) -> bool:
    """True when newer indexed material was uploaded to this unit AFTER the student's web search."""

    if unit is None or turn.answered_at is None:
        return False
    latest_mat = unit_latest_material.get(unit.unit_number)
    if latest_mat is None:
        return False
    return _as_utc(turn.answered_at) <= latest_mat


def _collect_unique_questions(questions: list[str], limit: int = 6) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in questions:
        cleaned = re.sub(r"\s+", " ", (raw or "").strip())
        if not cleaned:
            continue
        norm = cleaned.lower()
        if norm in seen:
            continue
        seen.add(norm)
        result.append(cleaned)
        if len(result) >= limit:
            break
    return result


def _ticket_refs_from_group(group_tickets: list[TicketRecord]) -> list[GapTicketRef]:
    return [
        GapTicketRef(
            id=tk.id,
            question=tk.question,
            student_name=tk.student_name,
            status=tk.status,
        )
        for tk in group_tickets
    ]


def load_document_unit_map(db: Session, class_id: uuid.UUID) -> dict[str, int]:
    """Map document_id string -> syllabus_unit_number for unit-linked materials."""

    rows = (
        db.query(Document.id, Document.syllabus_unit_number)
        .filter(
            Document.class_id == class_id,
            Document.syllabus_unit_number.isnot(None),
        )
        .all()
    )
    return {str(doc_id): int(unit_num) for doc_id, unit_num in rows}


def _extract_tokens(text: str) -> list[str]:
    return [
        tok
        for tok in re.findall(r"[a-zA-Z0-9_À-ỹ]+", (text or "").lower())
        if len(tok) >= 2 and tok not in _STOP_WORDS
    ]


def attribute_unit_deterministic(
    text: str,
    document_ids: list[str] | tuple[str, ...],
    units: list[UnitDescriptor],
    document_units: dict[str, int],
) -> UnitDescriptor | None:
    """Attribute an inquiry to a class syllabus unit via citations, unit number, or title overlap."""

    if not units:
        return None
    units_by_num = {u.unit_number: u for u in units}

    # 1. Explicit citation to a unit-linked document
    for doc_id in document_ids:
        unit_num = document_units.get(doc_id)
        if unit_num is not None and unit_num in units_by_num:
            return units_by_num[unit_num]

    lowered = (text or "").lower()
    if not lowered.strip():
        return None

    # 2. Explicit "Unit N" / "Chương N" / "Tuần N" mention in the question
    unit_match = _EXPLICIT_UNIT_RE.search(lowered)
    if unit_match:
        mentioned_num = int(unit_match.group(1))
        if mentioned_num in units_by_num:
            return units_by_num[mentioned_num]

    # 3. Exact unit title substring match (longest title first to avoid partial ambiguity)
    for unit in sorted(units, key=lambda u: -len(u.unit_title)):
        title_lower = unit.unit_title.lower().strip()
        if len(title_lower) >= 3 and title_lower in lowered:
            return unit

    # 4. Token overlap score against unit title (weight 3) and topic outline (weight 1)
    q_tokens = set(_extract_tokens(lowered))
    if not q_tokens:
        return None

    best_unit: UnitDescriptor | None = None
    best_score = 0
    for unit in units:
        title_tokens = set(_extract_tokens(unit.unit_title))
        outline_tokens = set(_extract_tokens(unit.outline)) - title_tokens
        score = sum(3 for t in title_tokens if t in q_tokens) + sum(
            1 for t in outline_tokens if t in q_tokens
        )
        if score > best_score:
            best_score = score
            best_unit = unit

    return best_unit


def infer_category_from_text(text: str) -> CategoryKey:
    """Course-agnostic fallback category classification when no explicit category is given."""

    lower = (text or "").lower()

    debugging_signals = (
        "error",
        "bug",
        "exception",
        "crash",
        "traceback",
        "mismatch",
        "refused",
        "failed",
        "timeout",
        "latency",
        "lỗi",
        "debug",
        "không chạy",
        "sai ở đâu",
        "hallucination",
        "rate limit",
    )
    if any(sig in lower for sig in debugging_signals):
        return "debugging"

    material_signals = (
        "slide",
        "tài liệu",
        "template",
        "bộ đề",
        "mock exam",
        "rubric",
        "syllabus",
        "đề cương",
        "bổ sung",
        "sơ đồ",
        "lecture note",
        "chưa có trong",
        "không thấy trong",
    )
    if any(sig in lower for sig in material_signals):
        return "materials"

    exercise_signals = (
        "code",
        "implement",
        "example",
        "snippet",
        "api",
        "endpoint",
        "pipeline",
        "viết",
        "cài đặt",
        "ví dụ",
        "bài tập",
        "tính tay",
        "thực hành",
        "step-by-step",
        "từng bước",
    )
    if any(sig in lower for sig in exercise_signals):
        return "exercises"

    enrichment_signals = (
        "ethics",
        "guardrail",
        "injection",
        "production",
        "advanced",
        "mở rộng",
        "nâng cao",
        "graphrag",
        "agentic",
        "ragas",
        "bảo mật",
        "beyond",
    )
    if any(sig in lower for sig in enrichment_signals):
        return "enrichment"

    others_signals = (
        "open-book",
        "thành viên",
        "lịch thi",
        "trọng số",
        "thời gian",
        "deploy lên cloud",
        "deadline",
        "quy định",
        "policy",
        "schedule",
        "grading",
    )
    if any(sig in lower for sig in others_signals):
        return "others"

    return "theory"


def _default_priority_for_category(category_key: CategoryKey) -> PriorityLevel:
    if category_key == "enrichment":
        return "Info"
    if category_key in ("debugging", "materials"):
        return "High"
    if category_key in ("exercises", "theory"):
        return "Medium"
    return "Low"


def _clean_question_to_title(question: str) -> str:
    """Clean conversational noise from a raw question as a deterministic fallback title."""

    cleaned = re.sub(r"\s+", " ", (question or "").strip())
    cleaned = _CONVERSATIONAL_PREFIX_RE.sub("", cleaned).strip()
    cleaned = cleaned.rstrip("?!. ").strip()
    if len(cleaned) > 110:
        cleaned = cleaned[:107].rsplit(" ", 1)[0].rstrip(",;:- ") + "..."
    if cleaned:
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned or "Student curriculum inquiry"


def _default_proposed_resolution(
    category_key: CategoryKey,
    unit_label: str,
    unit_title: str | None,
    issue_title: str,
) -> str:
    """Generate a tailored, unit-aware English resolution when AI synthesis is unavailable."""

    unit_ref = f"{unit_label} ({unit_title})" if unit_title and unit_title != unit_label else unit_label
    topic_short = issue_title[:75].rstrip(".")

    if category_key == "debugging":
        return (
            f"Add a troubleshooting checklist and common-error resolution example for "
            f"'{topic_short}' to {unit_ref} lab notes."
        )
    if category_key == "exercises":
        return (
            f"Add a worked step-by-step code example and guided practice exercise covering "
            f"'{topic_short}' to {unit_ref} materials."
        )
    if category_key == "materials":
        return (
            f"Update {unit_ref} course materials with a dedicated reference section and "
            f"visual summary addressing '{topic_short}'."
        )
    if category_key == "theory":
        return (
            f"Expand {unit_ref} lecture notes with a concise conceptual explanation and "
            f"comparison table clarifying '{topic_short}'."
        )
    if category_key == "enrichment":
        return (
            f"Curate an optional further-reading guide or bonus extension resource on "
            f"'{topic_short}' for interested students in {unit_ref}."
        )
    if category_key == "telemetry":
        return (
            f"Supplement {unit_ref} course materials with concise coverage and practical "
            f"examples for '{topic_short}' to reduce external web fallbacks."
        )
    return (
        f"Post a clear course announcement and FAQ note clarifying '{topic_short}' "
        f"under {unit_ref}."
    )


def _normalize_resolution_steps(raw: Any, fallback_summary: str) -> list[str]:
    """Clean and deduplicate AI-generated per-angle resolution bullets (1 to 4 concise items)."""

    steps: list[str] = []
    seen: set[str] = set()
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, str):
                continue
            cleaned = re.sub(r"^\s*[-•*]\s*", "", item.strip())
            cleaned = re.sub(r"\s+", " ", cleaned)
            if len(cleaned) < 8:
                continue
            norm = cleaned.lower()
            if norm in seen:
                continue
            seen.add(norm)
            steps.append(cleaned)
            if len(steps) >= 4:
                break
    if not steps and fallback_summary:
        steps = [fallback_summary]
    return steps


def _default_resolution_steps(
    questions: list[str],
    unit_label: str,
    unit_title: str | None,
    issue_title: str,
    fallback_category: CategoryKey,
) -> list[str]:
    """Build concise per-angle resolution bullets when a consolidated topic spans multiple intents."""

    unit_ref = f"{unit_label} ({unit_title})" if unit_title and unit_title != unit_label else unit_label
    topic_short = issue_title[:65].rstrip(".")

    intents: list[CategoryKey] = []
    for q in questions:
        inferred = infer_category_from_text(q)
        if inferred not in intents:
            intents.append(inferred)

    if len(intents) <= 1:
        return [_default_proposed_resolution(fallback_category, unit_label, unit_title, issue_title)]

    templates: dict[CategoryKey, str] = {
        "theory": f"Concept: Clarify core definitions and rules for '{topic_short}' in {unit_ref} slides.",
        "exercises": f"Code Example: Add a worked step-by-step code example covering '{topic_short}' to {unit_ref} lab notes.",
        "debugging": f"Debugging: Add common error pitfalls and a troubleshooting checklist for '{topic_short}' in {unit_ref}.",
        "materials": f"Materials: Supplement {unit_ref} notes with a visual summary section addressing '{topic_short}'.",
        "enrichment": f"Real-world Use: Include practical use cases or optional further reading on '{topic_short}'.",
        "others": f"Clarification: Post a concise FAQ note addressing logistics around '{topic_short}'.",
    }
    return [templates[intent] for intent in intents[:4] if intent in templates]


def _invoke_synthesis_llm(db: Session | None, system_prompt: str, user_prompt: str) -> str:
    """Call Gemini via the failover gateway (falling back to direct provider if needed)."""

    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=user_prompt),
    ]
    try:
        return gateway.invoke_chat(db, messages, allow_fallback=True)
    except Exception as gateway_exc:  # noqa: BLE001
        logger.warning(
            "Content-gap synthesis gateway call failed (%s); trying direct provider.",
            gateway_exc,
        )
        llm = get_llm_model()
        resp = llm.invoke(messages)
        raw = resp.content
        if isinstance(raw, list) and raw and isinstance(raw[0], dict):
            return str(raw[0].get("text", ""))
        return raw if isinstance(raw, str) else str(raw)


MAX_AI_TICKETS = 100
MAX_AI_WEB_CLUSTERS = 100
MAX_AI_MATERIAL_GROUPS = 120


def _synthesize_issues_ai(
    db: Session | None,
    course_name: str,
    units: list[UnitDescriptor],
    tickets: list[TicketRecord],
    web_turns: list[WebTurnRecord],
    unmatched_material_turns: list[tuple[str, str]] | None = None,
    web_turn_counts: list[int] | None = None,
    web_turn_intents: list[str] | None = None,
    web_turn_samples: list[list[str]] | None = None,
) -> dict[str, Any] | None:
    """Single batched LLM call that distills tickets & pre-clustered web turns into concise English gaps."""

    if "pytest" in sys.modules:
        return None
    unmatched_mat = unmatched_material_turns or []
    if not tickets and not web_turns and not unmatched_mat:
        return None

    # Cap input size to stay fast and well within prompt budgets.
    capped_tickets = tickets[:MAX_AI_TICKETS]
    capped_web = web_turns[:MAX_AI_WEB_CLUSTERS]
    capped_counts = (
        web_turn_counts[:MAX_AI_WEB_CLUSTERS]
        if web_turn_counts and len(web_turn_counts) >= len(capped_web)
        else [1] * len(capped_web)
    )
    capped_intents = (
        web_turn_intents[:MAX_AI_WEB_CLUSTERS]
        if web_turn_intents and len(web_turn_intents) >= len(capped_web)
        else ["general"] * len(capped_web)
    )
    capped_samples = (
        web_turn_samples[:MAX_AI_WEB_CLUSTERS]
        if web_turn_samples and len(web_turn_samples) >= len(capped_web)
        else [[w.question] for w in capped_web]
    )
    capped_mat = unmatched_mat[:MAX_AI_MATERIAL_GROUPS]

    if units:
        units_block = "\n".join(
            f"- Unit {u.unit_number}: {u.unit_title}"
            + (f" ({u.outline[:160]})" if u.outline else "")
            for u in units
        )
        valid_unit_numbers = [u.unit_number for u in units]
        unit_rule = (
            f"MUST be one exact integer from {valid_unit_numbers} (pick the closest matching syllabus unit; NEVER return null)."
        )
    else:
        units_block = "- (No syllabus units published yet; use null for unit_number)"
        valid_unit_numbers = []
        unit_rule = "use null."

    ticket_lines = [
        f"T{idx + 1} | explicit_category={t.explicit_category or 'none'} | "
        f"unit_hint={t.unit_hint.unit_number if t.unit_hint else 'none'} | "
        f"question=\"{t.question[:300]}\""
        for idx, t in enumerate(capped_tickets)
    ]
    web_lines = []
    for idx, w in enumerate(capped_web):
        samples_str = " ; ".join(f'"{s[:180]}"' for s in capped_samples[idx][:3])
        web_lines.append(
            f"W{idx + 1} (x{capped_counts[idx]}, intent={capped_intents[idx]}) | "
            f"unit_hint={w.unit_hint.unit_number if w.unit_hint else 'none'} | "
            f"samples=[{samples_str}]"
        )
    mat_lines = [
        f"M{idx + 1} | question=\"{q[:220]}\""
        for idx, (_, q) in enumerate(capped_mat)
    ]

    prompt = f"""You are a university curriculum analyst building an English Content Gap Dashboard for the course: "{course_name}".

Course Syllabus Units:
{units_block}

Active Student Tickets (open inquiries needing instructor action):
{chr(10).join(ticket_lines) if ticket_lines else "(none)"}

Web-Fallback Chat Pre-Clusters (grouped by unit & intent; xN = occurrences; samples show distinct student angles):
{chr(10).join(web_lines) if web_lines else "(none)"}

Course-Material Chat Inquiries needing Unit Attribution (already answered from course materials):
{chr(10).join(mat_lines) if mat_lines else "(none)"}

Your tasks:
1. Consolidate related student tickets AND related web-fallback pre-clusters into unified curriculum topics (`ticket_clusters`):
   - **CONSOLIDATE BY TOPIC:** Actively merge tickets in the same syllabus unit that stem from the same broader pedagogical topic or learning objective (e.g., pointer definition/operators, dangling pointers, and nullptr segfaults -> ONE shared topic) into a SINGLE `ticket_cluster`, so the instructor can resolve the underlying gap in one update instead of fragmented rows.
   - Only split tickets within the same topic if they have two DIFFERENT non-none `explicit_category` values.
   - EVERY ticket reference T1..T{len(capped_tickets)} MUST appear in exactly one ticket_cluster (never drop an active student ticket, because the instructor must still respond to it).
   - If a ticket asks about another programming language not taught in this course, cross-language comparisons (e.g. comparing this course's language to an external language), or extracurricular curiosity outside the syllabus:
     * Preserve explicit_category if set; otherwise set category_key="enrichment".
     * Set priority="Info".
     * Write proposed_resolution explicitly stating NO core syllabus update is needed (e.g. "Out-of-scope cross-language curiosity — no syllabus update needed; reply directly or share an optional external reading link.").
   - **MERGE RELATED WEB SEARCHES INTO TICKET TOPICS (`related_web_refs`):** Attach ANY in-scope web pre-cluster (W#) — across ALL intents (definition, code example, debugging, real-world use) — that belongs to the **same broader pedagogical topic in the same syllabus unit** as a ticket cluster into that cluster's `related_web_refs`. Keep truly unrelated concepts separate.
2. Filter & consolidate the remaining web-fallback pre-clusters (not listed in any ticket cluster's `related_web_refs`) into shared curriculum topics (`web_clusters`):
   - **CRITICAL SCOPE FILTER (`ignored_web_refs`):** Any web-fallback pre-cluster (W#) that primarily asks about **other programming languages not in this course's syllabus** (including generic comparisons with "higher-level languages" / "other languages"), unrelated frameworks/domains (e.g. game engines/hacking/unrelated stacks), pure file-listing meta questions (e.g. "what's in the syllabus spreadsheet"), or general off-syllabus curiosity MUST be placed in `"ignored_web_refs"` and **OMITTED from `web_clusters`**.
   - **CONSOLIDATE ACROSS ANGLES (`web_clusters`):** Merge remaining in-scope W# pre-clusters that cover the **same core syllabus concept** even if they have different intents (e.g. W1=definition + W2=code example + W3=debugging/real-world use for the same concept -> ONE shared topic), and capture every distinct angle inside `resolution_steps`!
3. For EVERY cluster (both ticket_clusters and in-scope web_clusters):
   - "issue_title": A sharp, distilled **English** topic title (6 to 14 words) summarizing the unified learning/material gap.
     * ALWAYS translate and synthesize into clean English even if the student wrote in Vietnamese.
     * NEVER copy verbatim conversational student text (e.g. never write "Thầy cô cho em hỏi..." or "Can you explain...").
   - "unit_number": {unit_rule}
   - "category_key": For ticket_clusters, preserve explicit_category when not "none"; otherwise choose exactly one of ["materials", "exercises", "theory", "debugging", "enrichment", "others"].
   - "priority": One of ["High", "Medium", "Low", "Info"] based on pedagogical impact (blocking errors, core lab/exam gaps = High; conceptual/code clarification = Medium; minor administrative/edge detail = Low; beyond-syllabus curiosity = Info).
   - "proposed_resolution": ONE concise **English** summary line (12 to 22 words) capturing the overall update needed.
   - "resolution_steps": An array of **1 to 4 crisp, angle-tagged English action bullets** (each 8 to 16 words) so the instructor sees EVERY distinct need inside the consolidated topic without a long wall of text:
     * Prefix each bullet with a short angle label + colon, e.g. `"Concept: ..."`, `"Code Example: ..."`, `"Debugging: ..."`, `"Real-world Use: ..."`, `"Build / Setup: ..."`, `"Policy / FAQ: ..."`.
     * Emit **1 bullet** if all inquiries in the cluster ask the exact same narrow thing.
     * Emit **2 to 4 bullets** (one per distinct sub-question/angle!) whenever the cluster merges multiple tickets or web searches asking different things (e.g., if 3 pointer tickets ask about definition/`&` `*` operators, dangling pointers, and `nullptr` segfaults, write 1 crisp bullet addressing each distinct need!).
     * Never repeat duplicate bullets and never output generic boilerplate.
4. Return "web_unit_map": a JSON object mapping EVERY in-scope W# ref (not in ignored_web_refs) to its best unit_number ({unit_rule}).
5. Return "material_unit_map": a JSON object mapping EVERY M# ref (M1..M{len(capped_mat)}) to its best unit_number ({unit_rule}) so material-covered questions are attributed accurately across syllabus units.

Return ONLY valid JSON matching this schema:
{{
  "ticket_clusters": [
    {{
      "ticket_refs": ["T1", "T2"],
      "related_web_refs": ["W1"],
      "issue_title": "...",
      "unit_number": 2,
      "category_key": "debugging",
      "priority": "High",
      "proposed_resolution": "...",
      "resolution_steps": [
        "Concept: ...",
        "Debugging: ..."
      ]
    }}
  ],
  "web_clusters": [
    {{
      "web_refs": ["W2", "W3"],
      "issue_title": "...",
      "unit_number": 2,
      "priority": "Medium",
      "proposed_resolution": "...",
      "resolution_steps": [
        "Concept: ...",
        "Code Example: ...",
        "Real-world Use: ..."
      ]
    }}
  ],
  "ignored_web_refs": ["W4"],
  "web_unit_map": {{
    "W1": 2,
    "W2": 2
  }},
  "material_unit_map": {{
    "M1": 1
  }}
}}
"""

    try:
        raw = _invoke_synthesis_llm(
            db,
            "You are an expert curriculum analyst. Return ONLY a strictly valid JSON object with concise English titles and concrete actionable resolutions.",
            prompt,
        )
        match = re.search(r"\{[\s\S]*\}", raw or "")
        if not match:
            return None
        parsed = json.loads(match.group(0))
        if not isinstance(parsed, dict):
            return None
        return parsed
    except Exception as exc:  # noqa: BLE001
        logger.warning("AI Content Gap dashboard synthesis failed, using deterministic fallback: %s", exc)
        return None


def _extract_citation_doc_ids(citations: Any) -> tuple[str, ...]:
    if not isinstance(citations, list):
        return ()
    ids: list[str] = []
    for item in citations:
        if isinstance(item, dict):
            doc_id = item.get("document_id")
            if isinstance(doc_id, str) and doc_id and doc_id not in ids:
                ids.append(doc_id)
    return tuple(ids)


def _normalize_priority(raw: Any, fallback: PriorityLevel) -> PriorityLevel:
    if isinstance(raw, str):
        mapped = {
            "high": "High",
            "medium": "Medium",
            "low": "Low",
            "info": "Info",
        }.get(raw.strip().lower())
        if mapped:
            return mapped  # type: ignore[return-value]
    return fallback


def _resolve_unit(
    unit_number: Any,
    fallback_unit: UnitDescriptor | None,
    units_by_num: dict[int, UnitDescriptor],
    default_unit: UnitDescriptor | None = None,
) -> UnitDescriptor | None:
    if isinstance(unit_number, int) and unit_number in units_by_num:
        return units_by_num[unit_number]
    if isinstance(unit_number, str) and unit_number.isdigit():
        num = int(unit_number)
        if num in units_by_num:
            return units_by_num[num]
    return fallback_unit or default_unit


def build_unit_metrics_and_issues(
    db: Session,
    *,
    class_id: uuid.UUID,
    course_name: str,
    chat_turns: list[dict[str, Any]],
    enrolled_count: int = 0,
) -> tuple[list[ContentGapUnitMetric], list[SynthesizedGapIssue], bool]:
    """Compute real per-unit telemetry and synthesized English gap issues for a class."""

    units = load_class_units(db, class_id)
    units_by_num = {u.unit_number: u for u in units}
    document_units = load_document_unit_map(db, class_id)
    unit_latest_material = load_unit_latest_material_times(db, class_id)
    thresholds = compute_web_gap_thresholds(enrolled_count)

    # 1. Load active tickets (exclude RESOLVED and EXPIRED)
    ticket_rows = (
        db.query(Ticket, User.full_name)
        .join(User, Ticket.student_id == User.id)
        .filter(
            Ticket.class_id == class_id,
            Ticket.status.notin_(("RESOLVED", "EXPIRED")),
        )
        .order_by(Ticket.created_at.desc(), Ticket.id.desc())
        .all()
    )

    ticket_records: list[TicketRecord] = []
    for ticket, student_name in ticket_rows:
        q_text = (ticket.question or ticket.original_question or "").strip()
        if is_trivial_inquiry(q_text):
            continue
        doc_ids = _extract_citation_doc_ids(ticket.citations)
        unit_hint = attribute_unit_deterministic(q_text, doc_ids, units, document_units)
        ticket_records.append(
            TicketRecord(
                id=str(ticket.id),
                student_id=str(ticket.student_id),
                student_name=(student_name or "Student").strip(),
                status=ticket.status or "OPEN",
                question=q_text,
                explicit_category=normalize_category_key(ticket.category),
                document_ids=doc_ids,
                unit_hint=unit_hint,
            )
        )

    default_unit: UnitDescriptor | None = units[0] if units else None

    # 2. Separate non-trivial web-fallback turns & material turns
    web_records: list[WebTurnRecord] = []
    material_turns: list[tuple[str, str, UnitDescriptor | None]] = []
    for turn in chat_turns:
        q_text = (turn.get("question") or "").strip()
        if is_trivial_inquiry(q_text):
            continue
        doc_ids = tuple(turn.get("document_ids") or ())
        unit_hint = attribute_unit_deterministic(q_text, doc_ids, units, document_units)
        turn_id = str(turn.get("answer_id") or uuid.uuid4())
        if turn.get("is_web"):
            raw_answered_at = turn.get("answered_at")
            web_records.append(
                WebTurnRecord(
                    id=turn_id,
                    user_id=str(turn.get("user_id") or ""),
                    question=q_text,
                    document_ids=doc_ids,
                    unit_hint=unit_hint,
                    answered_at=raw_answered_at if isinstance(raw_answered_at, datetime) else None,
                )
            )
        else:
            material_turns.append((turn_id, q_text, unit_hint))

    has_real_data = bool(ticket_records or web_records or material_turns)
    unmatched_material_turns = [
        (turn_id, q_text)
        for turn_id, q_text, unit_hint in material_turns
        if unit_hint is None
    ]

    # Pre-filter out-of-scope / meta-file web inquiries BEFORE calling LLM to save
    # tokens and preserve the prompt cap for genuine in-scope curriculum gaps.
    ignored_web_ids: set[str] = {
        w.id
        for w in web_records
        if is_external_language_or_off_scope(w.question, course_name, units)
        or is_meta_file_inquiry(w.question)
    }

    # Pre-cluster in-scope web questions by (unit_hint, intent_bucket) + domain-token
    # overlap BEFORE calling LLM so different student angles (definition vs. code example
    # vs. debugging/real-world) remain visible to AI and can be consolidated into one
    # unified topic with comprehensive multi-angle resolution bullets.
    web_pre_clusters: list[dict[str, Any]] = []
    web_group_by_norm: dict[str, int] = {}
    for w in web_records:
        if w.id in ignored_web_ids:
            continue
        norm_q = re.sub(r"\s+", " ", w.question.strip().lower())
        existing_idx = web_group_by_norm.get(norm_q)
        if existing_idx is not None:
            web_pre_clusters[existing_idx]["turns"].append(w)
            continue

        unit_hint_num = w.unit_hint.unit_number if w.unit_hint else None
        intent_key = infer_category_from_text(w.question)
        w_tokens = set(_extract_tokens(w.question))
        matched_idx: int | None = None
        for idx, cluster_entry in enumerate(web_pre_clusters):
            if (
                cluster_entry["unit_num"] == unit_hint_num
                and cluster_entry["intent"] == intent_key
                and _tokens_match_topic(w_tokens, cluster_entry["tokens"])
            ):
                matched_idx = idx
                break

        if matched_idx is not None:
            web_pre_clusters[matched_idx]["turns"].append(w)
            web_pre_clusters[matched_idx]["tokens"].update(w_tokens)
            web_group_by_norm[norm_q] = matched_idx
        else:
            new_idx = len(web_pre_clusters)
            web_pre_clusters.append(
                {
                    "unit_num": unit_hint_num,
                    "intent": intent_key,
                    "tokens": set(w_tokens),
                    "turns": [w],
                }
            )
            web_group_by_norm[norm_q] = new_idx

    # Prioritize highest-signal pre-clusters (most distinct students, highest
    # occurrence count, most recent) before applying the 100-cluster AI budget.
    # Any rare overflow beyond 100 completely disjoint topics is still preserved
    # in unit_metrics and processed by the deterministic fallback below.
    web_pre_clusters.sort(
        key=lambda entry: (
            -len({(w.user_id or "").strip() or w.id for w in entry["turns"]}),
            -len(entry["turns"]),
            -max(
                (_as_utc(w.answered_at).timestamp() if w.answered_at else 0.0)
                for w in entry["turns"]
            ),
        )
    )
    top_pre_clusters = web_pre_clusters[:MAX_AI_WEB_CLUSTERS]
    dedup_web_groups: list[list[WebTurnRecord]] = [entry["turns"] for entry in web_pre_clusters]
    prompt_web_reps = [entry["turns"][0] for entry in top_pre_clusters]
    prompt_web_counts = [len(entry["turns"]) for entry in top_pre_clusters]
    prompt_web_intents = [str(entry["intent"]) for entry in top_pre_clusters]
    prompt_web_samples = [
        _collect_unique_questions([w.question for w in entry["turns"]], limit=3)
        for entry in top_pre_clusters
    ]

    # Deduplicate identical unmatched material questions before sending to LLM so
    # 120 unique entries can attribute hundreds of material-covered turns accurately.
    dedup_mat_groups: list[list[tuple[str, str]]] = []
    mat_group_by_norm: dict[str, int] = {}
    for turn_id, q_text in unmatched_material_turns:
        norm_q = re.sub(r"\s+", " ", q_text.strip().lower())
        existing_idx = mat_group_by_norm.get(norm_q)
        if existing_idx is not None:
            dedup_mat_groups[existing_idx].append((turn_id, q_text))
        else:
            mat_group_by_norm[norm_q] = len(dedup_mat_groups)
            dedup_mat_groups.append([(turn_id, q_text)])

    dedup_mat_groups.sort(key=lambda grp: -len(grp))
    prompt_mat_reps = [grp[0] for grp in dedup_mat_groups[:MAX_AI_MATERIAL_GROUPS]]

    # 3. Synthesize English titles, unit attribution (including unmatched materials), and resolutions
    ai_payload = _synthesize_issues_ai(
        db=db,
        course_name=course_name,
        units=units,
        tickets=ticket_records,
        web_turns=prompt_web_reps,
        unmatched_material_turns=prompt_mat_reps,
        web_turn_counts=prompt_web_counts,
        web_turn_intents=prompt_web_intents,
        web_turn_samples=prompt_web_samples,
    )

    issues: list[SynthesizedGapIssue] = []
    ticket_by_ref = {f"T{i + 1}": rec for i, rec in enumerate(ticket_records[:MAX_AI_TICKETS])}
    web_group_by_ref = {
        f"W{i + 1}": grp for i, grp in enumerate(dedup_web_groups[:MAX_AI_WEB_CLUSTERS])
    }
    mat_group_by_ref = {
        f"M{i + 1}": grp for i, grp in enumerate(dedup_mat_groups[:MAX_AI_MATERIAL_GROUPS])
    }

    assigned_ticket_ids: set[str] = set()
    covered_web_ids: set[str] = set()
    web_unit_override: dict[str, UnitDescriptor | None] = {}
    material_unit_override: dict[str, UnitDescriptor | None] = {}
    # Track emitted ticket clusters so deterministic fallback can merge related
    # web turns into the same shared topic instead of creating fragmented rows.
    ticket_topic_index: list[dict[str, Any]] = []

    if ai_payload:
        for w_ref in ai_payload.get("ignored_web_refs") or []:
            if isinstance(w_ref, str) and w_ref in web_group_by_ref:
                for w_rec in web_group_by_ref[w_ref]:
                    ignored_web_ids.add(w_rec.id)

        raw_web_unit_map = ai_payload.get("web_unit_map")
        if isinstance(raw_web_unit_map, dict):
            for ref, u_num in raw_web_unit_map.items():
                grp = web_group_by_ref.get(str(ref))
                if grp:
                    for w_rec in grp:
                        web_unit_override[w_rec.id] = _resolve_unit(
                            u_num, w_rec.unit_hint, units_by_num, default_unit
                        )

        raw_mat_unit_map = ai_payload.get("material_unit_map")
        if isinstance(raw_mat_unit_map, dict):
            for ref, u_num in raw_mat_unit_map.items():
                mat_grp = mat_group_by_ref.get(str(ref))
                if mat_grp:
                    resolved_mat_unit = _resolve_unit(u_num, None, units_by_num, default_unit)
                    for mat_id, _ in mat_grp:
                        material_unit_override[mat_id] = resolved_mat_unit

        # Build ticket cluster issues from AI output
        for cluster in ai_payload.get("ticket_clusters") or []:
            if not isinstance(cluster, dict):
                continue
            refs = cluster.get("ticket_refs") or []
            matched_tickets = [
                ticket_by_ref[ref]
                for ref in refs
                if isinstance(ref, str)
                and ref in ticket_by_ref
                and ticket_by_ref[ref].id not in assigned_ticket_ids
            ]
            if not matched_tickets:
                continue

            # Split cluster if AI merged tickets with conflicting explicit categories
            grouped_by_cat: dict[CategoryKey | None, list[TicketRecord]] = {}
            for tk in matched_tickets:
                grouped_by_cat.setdefault(tk.explicit_category, []).append(tk)
            # Attach tickets without explicit category to the first explicit group if any
            explicit_keys = [k for k in grouped_by_cat if k is not None]
            if len(explicit_keys) == 1 and None in grouped_by_cat:
                grouped_by_cat[explicit_keys[0]].extend(grouped_by_cat.pop(None))

            for explicit_cat, group_tickets in grouped_by_cat.items():
                for tk in group_tickets:
                    assigned_ticket_ids.add(tk.id)

                cat_key: CategoryKey = (
                    explicit_cat
                    or normalize_category_key(cluster.get("category_key"))
                    or infer_category_from_text(group_tickets[0].question)
                )
                if cat_key == "telemetry":
                    cat_key = "others"

                unit = _resolve_unit(
                    cluster.get("unit_number"),
                    next((tk.unit_hint for tk in group_tickets if tk.unit_hint), None),
                    units_by_num,
                    default_unit,
                )

                related_web_turns: list[WebTurnRecord] = []
                for w_ref in cluster.get("related_web_refs") or []:
                    if isinstance(w_ref, str) and w_ref in web_group_by_ref:
                        for w_rec in web_group_by_ref[w_ref]:
                            if w_rec.id not in covered_web_ids and w_rec.id not in ignored_web_ids:
                                covered_web_ids.add(w_rec.id)
                                if w_rec.id not in web_unit_override and unit is not None:
                                    web_unit_override[w_rec.id] = unit
                                if not _is_addressed_by_unit_material(w_rec, unit, unit_latest_material):
                                    related_web_turns.append(w_rec)

                related_web_count, _ = _dedup_web_turn_metrics(related_web_turns)

                unit_label = unit.unit_label if unit else "General"
                unit_title = unit.unit_title if unit else None

                title = str(cluster.get("issue_title") or "").strip()
                if len(title) < 6:
                    title = _clean_question_to_title(group_tickets[0].question)

                resolution = str(cluster.get("proposed_resolution") or "").strip()
                if len(resolution) < 10:
                    resolution = _default_proposed_resolution(cat_key, unit_label, unit_title, title)

                ticket_count = len(group_tickets)
                student_ids = {tk.student_id for tk in group_tickets if tk.student_id}
                student_ids.update(w.user_id for w in related_web_turns if w.user_id)
                student_count = max(1, len(student_ids))
                base_priority = _normalize_priority(
                    cluster.get("priority"), _default_priority_for_category(cat_key)
                )
                priority = base_priority
                if cat_key == "enrichment":
                    priority = "Medium" if ticket_count >= 3 else "Info"
                elif (
                    ticket_count >= 3
                    or (
                        related_web_count > 0
                        and (ticket_count + related_web_count) >= thresholds.min_searches
                        and student_count >= thresholds.min_students
                    )
                ) and priority in ("Medium", "Low"):
                    priority = "High"

                latest = group_tickets[0]
                if related_web_count > 0:
                    priority_reason = (
                        f"{ticket_count} ticket{'s' if ticket_count > 1 else ''} + "
                        f"{related_web_count} related web search{'es' if related_web_count > 1 else ''} "
                        f"across {student_count} student{'s' if student_count > 1 else ''}. Consolidated topic."
                    )
                elif ticket_count > 1:
                    priority_reason = (
                        f"{ticket_count} tickets reported across {student_count} "
                        f"student{'s' if student_count > 1 else ''}. Consolidated topic."
                    )
                else:
                    priority_reason = f"Ticket #{latest.id[:8]} • {latest.student_name} ({latest.status})."

                topic_tokens: set[str] = set(_extract_tokens(title))
                for tk in group_tickets:
                    topic_tokens.update(_extract_tokens(tk.question))
                for w_rec in related_web_turns:
                    topic_tokens.update(_extract_tokens(w_rec.question))

                sample_questions = _collect_unique_questions(
                    [tk.question for tk in group_tickets] + [w.question for w in related_web_turns]
                )
                resolution_steps = _normalize_resolution_steps(
                    cluster.get("resolution_steps"), resolution
                )
                issue_idx = len(issues)
                issues.append(
                    SynthesizedGapIssue(
                        id=latest.id,
                        source="ticket",
                        issue_title=title,
                        sample_question=latest.question,
                        sample_questions=sample_questions,
                        unit_number=unit.unit_number if unit else None,
                        unit_label=unit_label,
                        unit_title=unit_title,
                        category_key=cat_key,
                        category_label=CATEGORY_LABELS[cat_key],
                        priority=priority,
                        priority_reason=priority_reason,
                        proposed_resolution=resolution,
                        resolution_steps=resolution_steps,
                        ticket_count=ticket_count,
                        web_query_count=related_web_count,
                        student_count=student_count,
                        ticket_ids=[tk.id for tk in group_tickets],
                        ticket_items=_ticket_refs_from_group(group_tickets),
                    )
                )
                ticket_topic_index.append(
                    {
                        "issue_idx": issue_idx,
                        "unit_number": unit.unit_number if unit else None,
                        "tokens": topic_tokens,
                        "student_ids": student_ids,
                        "web_turns": list(related_web_turns),
                        "ticket_questions": [tk.question for tk in group_tickets],
                    }
                )

        # Build web-only cluster issues from AI output (skipping ignored/out-of-scope
        # queries, auto-clearing turns older than the unit's latest material upload,
        # and suppressing low-volume clusters below dual-trigger thresholds).
        for idx, cluster in enumerate(ai_payload.get("web_clusters") or []):
            if not isinstance(cluster, dict):
                continue
            refs = cluster.get("web_refs") or []
            matched_web: list[WebTurnRecord] = []
            for ref in refs:
                if isinstance(ref, str) and ref in web_group_by_ref:
                    for w_rec in web_group_by_ref[ref]:
                        if w_rec.id not in covered_web_ids and w_rec.id not in ignored_web_ids:
                            matched_web.append(w_rec)
            if not matched_web:
                continue
            for w in matched_web:
                covered_web_ids.add(w.id)

            unit = _resolve_unit(
                cluster.get("unit_number"),
                next((w.unit_hint for w in matched_web if w.unit_hint), None),
                units_by_num,
                default_unit,
            )
            # Always record unit attribution for the left coverage bar chart even if
            # this topic was addressed by newer materials or stays below threshold.
            for w in matched_web:
                if w.id not in web_unit_override and unit is not None:
                    web_unit_override[w.id] = unit

            active_web = [
                w
                for w in matched_web
                if not _is_addressed_by_unit_material(w, unit, unit_latest_material)
            ]
            if not active_web:
                continue

            web_stats = _compute_web_topic_stats(active_web)
            evaluated = _evaluate_web_gap_priority(web_stats, thresholds)
            if evaluated is None:
                continue
            priority, priority_reason, display_web_count = evaluated

            unit_label = unit.unit_label if unit else "General"
            unit_title = unit.unit_title if unit else None
            title = str(cluster.get("issue_title") or "").strip()
            if len(title) < 6:
                title = _clean_question_to_title(active_web[0].question)

            resolution = str(cluster.get("proposed_resolution") or "").strip()
            if len(resolution) < 10:
                resolution = _default_proposed_resolution("telemetry", unit_label, unit_title, title)
            resolution_steps = _normalize_resolution_steps(
                cluster.get("resolution_steps"), resolution
            )

            issues.append(
                SynthesizedGapIssue(
                    id=f"web-cluster-{idx + 1}-{active_web[0].id[:8]}",
                    source="web_search",
                    issue_title=title,
                    sample_question=active_web[0].question,
                    sample_questions=_collect_unique_questions([w.question for w in active_web]),
                    unit_number=unit.unit_number if unit else None,
                    unit_label=unit_label,
                    unit_title=unit_title,
                    category_key="telemetry",
                    category_label=CATEGORY_LABELS["telemetry"],
                    priority=priority,
                    priority_reason=priority_reason,
                    proposed_resolution=resolution,
                    resolution_steps=resolution_steps,
                    ticket_count=0,
                    web_query_count=display_web_count,
                    student_count=web_stats.student_count,
                    ticket_ids=[],
                    ticket_items=[],
                )
            )

    # 4. Deterministic fallback for any unassigned tickets (e.g. pytest or omitted by AI)
    unassigned_tickets = [tk for tk in ticket_records if tk.id not in assigned_ticket_ids]
    if unassigned_tickets:
        fallback_ticket_clusters: list[dict[str, Any]] = []
        for tk in unassigned_tickets:
            is_ext = is_external_language_or_off_scope(tk.question, course_name, units)
            cat_key = (
                tk.explicit_category
                or ("enrichment" if is_ext else infer_category_from_text(tk.question))
            )
            if cat_key == "telemetry":
                cat_key = "others"
            unit_num = tk.unit_hint.unit_number if tk.unit_hint else None
            tk_tokens = set(_extract_tokens(tk.question))

            matched_group: dict[str, Any] | None = None
            for grp in fallback_ticket_clusters:
                if grp["cat_key"] == cat_key and grp["unit_num"] == unit_num and _tokens_match_topic(
                    tk_tokens, grp["tokens"]
                ):
                    matched_group = grp
                    break
            if matched_group is not None:
                matched_group["tickets"].append(tk)
                matched_group["tokens"].update(tk_tokens)
            else:
                fallback_ticket_clusters.append(
                    {
                        "cat_key": cat_key,
                        "unit_num": unit_num,
                        "tokens": set(tk_tokens),
                        "tickets": [tk],
                    }
                )

        for grp in fallback_ticket_clusters:
            cat_key = grp["cat_key"]
            unit_num = grp["unit_num"]
            group_tickets: list[TicketRecord] = grp["tickets"]
            latest = group_tickets[0]
            unit = (
                units_by_num.get(unit_num)
                if unit_num is not None
                else (latest.unit_hint or default_unit)
            )
            unit_label = unit.unit_label if unit else "General"
            unit_title = unit.unit_title if unit else None
            title = _clean_question_to_title(latest.question)
            is_ext_group = is_external_language_or_off_scope(latest.question, course_name, units)
            resolution = (
                "Out-of-scope cross-language or external curiosity — no core syllabus update needed; "
                "reply directly or share an optional external reference link."
                if is_ext_group
                else _default_proposed_resolution(cat_key, unit_label, unit_title, title)
            )

            ticket_count = len(group_tickets)
            student_ids = {tk.student_id for tk in group_tickets if tk.student_id}
            student_count = max(1, len(student_ids))
            priority = _default_priority_for_category(cat_key)
            if cat_key == "enrichment":
                priority = "Medium" if ticket_count >= 3 else "Info"
            elif ticket_count >= 3 and priority in ("Medium", "Low"):
                priority = "High"

            priority_reason = (
                f"{ticket_count} tickets reported across {student_count} "
                f"student{'s' if student_count > 1 else ''}. Consolidated topic."
                if ticket_count > 1
                else f"Ticket #{latest.id[:8]} • {latest.student_name} ({latest.status})."
            )

            ticket_qs = [tk.question for tk in group_tickets]
            resolution_steps = (
                [resolution]
                if is_ext_group
                else _default_resolution_steps(ticket_qs, unit_label, unit_title, title, cat_key)
            )

            issue_idx = len(issues)
            issues.append(
                SynthesizedGapIssue(
                    id=latest.id,
                    source="ticket",
                    issue_title=title,
                    sample_question=latest.question,
                    sample_questions=_collect_unique_questions(ticket_qs),
                    unit_number=unit.unit_number if unit else None,
                    unit_label=unit_label,
                    unit_title=unit_title,
                    category_key=cat_key,
                    category_label=CATEGORY_LABELS[cat_key],
                    priority=priority,
                    priority_reason=priority_reason,
                    proposed_resolution=resolution,
                    resolution_steps=resolution_steps,
                    ticket_count=ticket_count,
                    web_query_count=0,
                    student_count=student_count,
                    ticket_ids=[tk.id for tk in group_tickets],
                    ticket_items=_ticket_refs_from_group(group_tickets),
                )
            )
            ticket_topic_index.append(
                {
                    "issue_idx": issue_idx,
                    "unit_number": unit.unit_number if unit else None,
                    "tokens": set(grp["tokens"]),
                    "student_ids": student_ids,
                    "web_turns": [],
                    "ticket_questions": [tk.question for tk in group_tickets],
                }
            )

    # 5. Deterministic fallback for any unassigned in-scope web-fallback turns:
    #    (a) Skip turns already addressed by newer unit material uploads.
    #    (b) Merge related unaddressed web turns into matching active ticket topics first.
    #    (c) Consolidate remaining web turns into shared topics per unit and
    #        only emit topics that pass dual-trigger thresholds.
    unassigned_web = [
        w
        for w in web_records
        if w.id not in covered_web_ids and w.id not in ignored_web_ids
    ]
    if unassigned_web:
        remaining_web: list[WebTurnRecord] = []
        updated_ticket_entries: set[int] = set()

        for w in unassigned_web:
            unit = web_unit_override.get(w.id, w.unit_hint) or default_unit
            if _is_addressed_by_unit_material(w, unit, unit_latest_material):
                continue
            unit_num = unit.unit_number if unit else None
            w_tokens = set(_extract_tokens(w.question))

            matched_ticket_entry: dict[str, Any] | None = None
            for entry in ticket_topic_index:
                if entry["unit_number"] == unit_num and _tokens_match_topic(w_tokens, entry["tokens"]):
                    matched_ticket_entry = entry
                    break

            if matched_ticket_entry is not None:
                covered_web_ids.add(w.id)
                matched_ticket_entry["web_turns"].append(w)
                matched_ticket_entry["tokens"].update(w_tokens)
                if w.user_id:
                    matched_ticket_entry["student_ids"].add(w.user_id)
                updated_ticket_entries.add(matched_ticket_entry["issue_idx"])
            else:
                remaining_web.append(w)

        for entry in ticket_topic_index:
            issue_idx = entry["issue_idx"]
            if issue_idx not in updated_ticket_entries:
                continue
            existing = issues[issue_idx]
            related_web_count, _ = _dedup_web_turn_metrics(entry["web_turns"])
            student_count = max(1, len(entry["student_ids"]))
            priority = existing.priority
            if (
                existing.category_key != "enrichment"
                and related_web_count > 0
                and (existing.ticket_count + related_web_count) >= thresholds.min_searches
                and student_count >= thresholds.min_students
                and priority in ("Medium", "Low")
            ):
                priority = "High"
            priority_reason = (
                f"{existing.ticket_count} ticket{'s' if existing.ticket_count > 1 else ''} + "
                f"{related_web_count} related web search{'es' if related_web_count > 1 else ''} "
                f"across {student_count} student{'s' if student_count > 1 else ''}. Consolidated topic."
            )
            merged_questions = _collect_unique_questions(
                list(entry.get("ticket_questions") or [])
                + [w.question for w in entry["web_turns"]]
            )
            merged_steps = (
                existing.resolution_steps
                if len(existing.resolution_steps) > 1 or existing.category_key == "enrichment"
                else _default_resolution_steps(
                    merged_questions,
                    existing.unit_label,
                    existing.unit_title,
                    existing.issue_title,
                    existing.category_key,
                )
            )
            issues[issue_idx] = existing.model_copy(
                update={
                    "web_query_count": related_web_count,
                    "student_count": student_count,
                    "priority": priority,
                    "priority_reason": priority_reason,
                    "sample_questions": merged_questions,
                    "resolution_steps": merged_steps,
                }
            )

        web_topic_clusters: list[dict[str, Any]] = []
        for w in remaining_web:
            unit = web_unit_override.get(w.id, w.unit_hint) or default_unit
            unit_num = unit.unit_number if unit else None
            w_tokens = set(_extract_tokens(w.question))

            matched_web_grp: dict[str, Any] | None = None
            for grp in web_topic_clusters:
                if grp["unit_num"] == unit_num and _tokens_match_topic(w_tokens, grp["tokens"]):
                    matched_web_grp = grp
                    break
            if matched_web_grp is not None:
                matched_web_grp["turns"].append(w)
                matched_web_grp["tokens"].update(w_tokens)
            else:
                web_topic_clusters.append(
                    {
                        "unit_num": unit_num,
                        "tokens": set(w_tokens),
                        "turns": [w],
                    }
                )

        for idx, grp in enumerate(web_topic_clusters):
            group_web: list[WebTurnRecord] = grp["turns"]
            web_stats = _compute_web_topic_stats(group_web)
            evaluated = _evaluate_web_gap_priority(web_stats, thresholds)
            if evaluated is None:
                continue
            priority, priority_reason, display_web_count = evaluated

            unit_num = grp["unit_num"]
            unit = (
                units_by_num.get(unit_num)
                if unit_num is not None
                else (group_web[0].unit_hint or default_unit)
            )
            unit_label = unit.unit_label if unit else "General"
            unit_title = unit.unit_title if unit else None
            title = _clean_question_to_title(group_web[0].question)
            resolution = _default_proposed_resolution("telemetry", unit_label, unit_title, title)
            web_qs = [w.question for w in group_web]
            resolution_steps = _default_resolution_steps(
                web_qs, unit_label, unit_title, title, "telemetry"
            )

            issues.append(
                SynthesizedGapIssue(
                    id=f"web-fallback-{idx + 1}-{group_web[0].id[:8]}",
                    source="web_search",
                    issue_title=title,
                    sample_question=group_web[0].question,
                    sample_questions=_collect_unique_questions(web_qs),
                    unit_number=unit.unit_number if unit else None,
                    unit_label=unit_label,
                    unit_title=unit_title,
                    category_key="telemetry",
                    category_label=CATEGORY_LABELS["telemetry"],
                    priority=priority,
                    priority_reason=priority_reason,
                    proposed_resolution=resolution,
                    resolution_steps=resolution_steps,
                    ticket_count=0,
                    web_query_count=display_web_count,
                    student_count=web_stats.student_count,
                    ticket_ids=[],
                    ticket_items=[],
                )
            )

    # Sort issues: Priority -> combined impact count -> unit
    issues.sort(
        key=lambda item: (
            _PRIORITY_ORDER.get(item.priority, 9),
            -max(item.ticket_count + item.web_query_count, 1),
            item.unit_number if item.unit_number is not None else 999,
            item.issue_title.lower(),
        )
    )

    # 6. Build accurate per-unit metrics for the left bar chart (strictly across real syllabus units)
    unit_buckets: dict[int | None, dict[str, int]] = {
        u.unit_number: {"material": 0, "web": 0} for u in units
    }
    general_bucket = {"material": 0, "web": 0}

    for turn_id, _, unit_hint in material_turns:
        resolved_unit = unit_hint or material_unit_override.get(turn_id) or default_unit
        if resolved_unit is not None and resolved_unit.unit_number in unit_buckets:
            unit_buckets[resolved_unit.unit_number]["material"] += 1
        else:
            general_bucket["material"] += 1

    for w in web_records:
        if w.id in ignored_web_ids:
            continue
        resolved_unit = web_unit_override.get(w.id) or w.unit_hint or default_unit
        if resolved_unit is not None and resolved_unit.unit_number in unit_buckets:
            unit_buckets[resolved_unit.unit_number]["web"] += 1
        else:
            general_bucket["web"] += 1

    unit_metrics: list[ContentGapUnitMetric] = [
        ContentGapUnitMetric(
            unit_number=u.unit_number,
            unit_label=u.unit_label,
            unit_title=u.unit_title,
            material_answers=unit_buckets[u.unit_number]["material"],
            web_fallbacks=unit_buckets[u.unit_number]["web"],
            total_queries=unit_buckets[u.unit_number]["material"] + unit_buckets[u.unit_number]["web"],
        )
        for u in units
    ]

    # Only fall back to a General bucket when the class has no syllabus units at all.
    if not unit_metrics:
        unit_metrics.append(
            ContentGapUnitMetric(
                unit_number=None,
                unit_label="General",
                unit_title=course_name or "General Course Inquiries",
                material_answers=general_bucket["material"],
                web_fallbacks=general_bucket["web"],
                total_queries=general_bucket["material"] + general_bucket["web"],
            )
        )

    return unit_metrics, issues, has_real_data
