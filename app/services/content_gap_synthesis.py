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
import re
import sys
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from sqlalchemy.orm import Session

from app.models.document import Document, SyllabusDraftUnit, SyllabusUnit
from app.models.ticket import Ticket
from app.models.user import User
from app.schemas.content_gap import ContentGapUnitMetric, SynthesizedGapIssue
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


def _synthesize_issues_ai(
    db: Session | None,
    course_name: str,
    units: list[UnitDescriptor],
    tickets: list[TicketRecord],
    web_turns: list[WebTurnRecord],
    unmatched_material_turns: list[tuple[str, str]] | None = None,
    web_turn_counts: list[int] | None = None,
) -> dict[str, Any] | None:
    """Single batched LLM call that distills tickets & web turns into concise English gaps."""

    if "pytest" in sys.modules:
        return None
    unmatched_mat = unmatched_material_turns or []
    if not tickets and not web_turns and not unmatched_mat:
        return None

    # Cap input size to stay fast and well within prompt budgets.
    capped_tickets = tickets[:50]
    capped_web = web_turns[:50]
    capped_counts = (
        web_turn_counts[:50] if web_turn_counts and len(web_turn_counts) >= len(capped_web) else [1] * len(capped_web)
    )
    capped_mat = unmatched_mat[:60]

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
    web_lines = [
        f"W{idx + 1} (x{capped_counts[idx]}) | unit_hint={w.unit_hint.unit_number if w.unit_hint else 'none'} | "
        f"question=\"{w.question[:300]}\""
        for idx, w in enumerate(capped_web)
    ]
    mat_lines = [
        f"M{idx + 1} | question=\"{q[:220]}\""
        for idx, (_, q) in enumerate(capped_mat)
    ]

    prompt = f"""You are a university curriculum analyst building an English Content Gap Dashboard for the course: "{course_name}".

Course Syllabus Units:
{units_block}

Active Student Tickets (open inquiries needing instructor action):
{chr(10).join(ticket_lines) if ticket_lines else "(none)"}

Web-Fallback Chat Inquiries (deduplicated; xN = number of occurrences):
{chr(10).join(web_lines) if web_lines else "(none)"}

Course-Material Chat Inquiries needing Unit Attribution (already answered from course materials):
{chr(10).join(mat_lines) if mat_lines else "(none)"}

Your tasks:
1. Cluster semantically duplicate/overlapping tickets into concise gap themes (ticket_clusters).
   - IMPORTANT: Only merge two tickets if they ask about the same core topic AND share the same explicit_category (or at least one has explicit_category=none).
   - EVERY ticket reference T1..T{len(capped_tickets)} MUST appear in exactly one ticket_cluster (never drop an active student ticket, because the instructor must still respond to it).
   - If a ticket asks about another programming language not taught in this course, cross-language comparisons (e.g. comparing this course's language to an external language), or extracurricular curiosity outside the syllabus:
     * Preserve explicit_category if set; otherwise set category_key="enrichment".
     * Set priority="Info".
     * Write proposed_resolution explicitly stating NO core syllabus update is needed (e.g. "Out-of-scope cross-language curiosity — no syllabus update needed; reply directly or share an optional external reading link.").
   - Only list a web inquiry (W#) in a ticket cluster's "related_web_refs" when W# asks about the **EXACT same narrow sub-topic** as that ticket (e.g. both about pointer dereference or both about memory leaks in new/delete). Do NOT absorb distinct technical sub-topics (e.g. keep Fibonacci recursion/memoization separate from a nullptr segfault ticket!).
2. Filter & cluster the remaining web-fallback inquiries (not listed in any ticket cluster's related_web_refs):
   - **CRITICAL SCOPE FILTER (`ignored_web_refs`):** Any web-fallback inquiry (W#) that primarily asks about **other programming languages not in this course's syllabus** (including generic comparisons with "higher-level languages" / "other languages"), unrelated frameworks/domains (e.g. game engines/hacking/unrelated stacks), pure file-listing meta questions (e.g. "what's in the syllabus spreadsheet"), or general off-syllabus curiosity MUST be placed in `"ignored_web_refs"` and **OMITTED from `web_clusters`** — instructors must NOT be told to update course materials with another language's content!
   - **KEEP IN `web_clusters`:** In-scope course gaps AND in-scope comparisons between concepts taught inside THIS course's syllabus (e.g. comparing two algorithms, data structures, or techniques belonging to the units above).
3. For EVERY cluster (both ticket_clusters and in-scope web_clusters):
   - "issue_title": A sharp, distilled **English** title (6 to 14 words) summarizing the core technical or learning gap.
     * ALWAYS translate and synthesize into clean English even if the student wrote in Vietnamese.
     * NEVER copy verbatim conversational student text (e.g. never write "Thầy cô cho em hỏi..." or "Can you explain...").
   - "unit_number": {unit_rule}
   - "category_key": For ticket_clusters, preserve explicit_category when not "none"; otherwise choose exactly one of ["materials", "exercises", "theory", "debugging", "enrichment", "others"].
   - "priority": One of ["High", "Medium", "Low", "Info"] based on pedagogical impact (blocking errors, core lab/exam gaps = High; conceptual/code clarification = Medium; minor administrative/edge detail = Low; beyond-syllabus curiosity = Info).
   - "proposed_resolution": ONE concrete, specific, actionable **English** recommendation (12 to 24 words) telling the instructor exactly what to add, clarify, or update in that unit's lecture notes, lab guide, or exam/project rubric to close THIS specific gap (or noting no syllabus update is needed for out-of-scope enrichment tickets). Never output generic boilerplate.
4. Return "web_unit_map": a JSON object mapping EVERY in-scope W# ref (not in ignored_web_refs) to its best unit_number ({unit_rule}).
5. Return "material_unit_map": a JSON object mapping EVERY M# ref (M1..M{len(capped_mat)}) to its best unit_number ({unit_rule}) so material-covered questions are attributed accurately across syllabus units.

Return ONLY valid JSON matching this schema:
{{
  "ticket_clusters": [
    {{
      "ticket_refs": ["T1"],
      "related_web_refs": [],
      "issue_title": "...",
      "unit_number": 2,
      "category_key": "exercises",
      "priority": "High",
      "proposed_resolution": "..."
    }}
  ],
  "web_clusters": [
    {{
      "web_refs": ["W1"],
      "issue_title": "...",
      "unit_number": 2,
      "priority": "Medium",
      "proposed_resolution": "..."
    }}
  ],
  "ignored_web_refs": ["W2"],
  "web_unit_map": {{
    "W1": 2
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
) -> tuple[list[ContentGapUnitMetric], list[SynthesizedGapIssue], bool]:
    """Compute real per-unit telemetry and synthesized English gap issues for a class."""

    units = load_class_units(db, class_id)
    units_by_num = {u.unit_number: u for u in units}
    document_units = load_document_unit_map(db, class_id)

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
            web_records.append(
                WebTurnRecord(
                    id=turn_id,
                    user_id=str(turn.get("user_id") or ""),
                    question=q_text,
                    document_ids=doc_ids,
                    unit_hint=unit_hint,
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

    # Deduplicate identical in-scope web questions before passing to LLM so
    # 50 unique entries can represent hundreds of real student queries.
    dedup_web_groups: list[list[WebTurnRecord]] = []
    web_group_by_norm: dict[str, int] = {}
    for w in web_records:
        if w.id in ignored_web_ids:
            continue
        norm_q = re.sub(r"\s+", " ", w.question.strip().lower())
        existing_idx = web_group_by_norm.get(norm_q)
        if existing_idx is not None:
            dedup_web_groups[existing_idx].append(w)
        else:
            web_group_by_norm[norm_q] = len(dedup_web_groups)
            dedup_web_groups.append([w])

    prompt_web_reps = [grp[0] for grp in dedup_web_groups[:50]]
    prompt_web_counts = [len(grp) for grp in dedup_web_groups[:50]]

    # Deduplicate identical unmatched material questions before sending to LLM so
    # 60 unique entries can attribute hundreds of material-covered turns accurately.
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

    prompt_mat_reps = [grp[0] for grp in dedup_mat_groups[:60]]

    # 3. Synthesize English titles, unit attribution (including unmatched materials), and resolutions
    ai_payload = _synthesize_issues_ai(
        db=db,
        course_name=course_name,
        units=units,
        tickets=ticket_records,
        web_turns=prompt_web_reps,
        unmatched_material_turns=prompt_mat_reps,
        web_turn_counts=prompt_web_counts,
    )

    issues: list[SynthesizedGapIssue] = []
    ticket_by_ref = {f"T{i + 1}": rec for i, rec in enumerate(ticket_records[:50])}
    web_group_by_ref = {f"W{i + 1}": grp for i, grp in enumerate(dedup_web_groups[:50])}
    mat_group_by_ref = {f"M{i + 1}": grp for i, grp in enumerate(dedup_mat_groups[:60])}

    assigned_ticket_ids: set[str] = set()
    covered_web_ids: set[str] = set()
    web_unit_override: dict[str, UnitDescriptor | None] = {}
    material_unit_override: dict[str, UnitDescriptor | None] = {}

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

                related_web_count = 0
                for w_ref in cluster.get("related_web_refs") or []:
                    if isinstance(w_ref, str) and w_ref in web_group_by_ref:
                        for w_rec in web_group_by_ref[w_ref]:
                            if w_rec.id not in covered_web_ids and w_rec.id not in ignored_web_ids:
                                covered_web_ids.add(w_rec.id)
                                related_web_count += 1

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
                unit_label = unit.unit_label if unit else "General"
                unit_title = unit.unit_title if unit else None

                title = str(cluster.get("issue_title") or "").strip()
                if len(title) < 6:
                    title = _clean_question_to_title(group_tickets[0].question)

                resolution = str(cluster.get("proposed_resolution") or "").strip()
                if len(resolution) < 10:
                    resolution = _default_proposed_resolution(cat_key, unit_label, unit_title, title)

                ticket_count = len(group_tickets)
                student_count = max(1, len({tk.student_id for tk in group_tickets}))
                base_priority = _normalize_priority(
                    cluster.get("priority"), _default_priority_for_category(cat_key)
                )
                priority = base_priority
                if cat_key == "enrichment":
                    priority = "Medium" if ticket_count >= 3 else "Info"
                elif ticket_count >= 3 and priority in ("Medium", "Low"):
                    priority = "High"

                latest = group_tickets[0]
                priority_reason = (
                    f"{ticket_count} tickets reported across {student_count} "
                    f"student{'s' if student_count > 1 else ''}. Trending topic."
                    if ticket_count > 1
                    else f"Ticket #{latest.id[:8]} • {latest.student_name} ({latest.status})."
                )

                issues.append(
                    SynthesizedGapIssue(
                        id=latest.id,
                        source="ticket",
                        issue_title=title,
                        sample_question=latest.question,
                        unit_number=unit.unit_number if unit else None,
                        unit_label=unit_label,
                        unit_title=unit_title,
                        category_key=cat_key,
                        category_label=CATEGORY_LABELS[cat_key],
                        priority=priority,
                        priority_reason=priority_reason,
                        proposed_resolution=resolution,
                        ticket_count=ticket_count,
                        web_query_count=related_web_count,
                        student_count=student_count,
                        ticket_ids=[tk.id for tk in group_tickets],
                    )
                )

        # Build web-only cluster issues from AI output (skipping ignored/out-of-scope web queries)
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
            for w in matched_web:
                if w.id not in web_unit_override and unit is not None:
                    web_unit_override[w.id] = unit

            unit_label = unit.unit_label if unit else "General"
            unit_title = unit.unit_title if unit else None
            title = str(cluster.get("issue_title") or "").strip()
            if len(title) < 6:
                title = _clean_question_to_title(matched_web[0].question)

            resolution = str(cluster.get("proposed_resolution") or "").strip()
            if len(resolution) < 10:
                resolution = _default_proposed_resolution("telemetry", unit_label, unit_title, title)

            count = len(matched_web)
            student_count = max(1, len({w.user_id for w in matched_web if w.user_id}))
            if count >= 10:
                priority: PriorityLevel = "High"
                priority_reason = (
                    f"High web search reliance: {count} student inquiries triggered external "
                    "web search (Threshold: ≥10 searches)."
                )
            elif count >= 4:
                priority = "Medium"
                priority_reason = (
                    f"Moderate web search reliance: {count} student inquiries triggered external "
                    "web search (Threshold: 4–9 searches)."
                )
            else:
                priority = "Low"
                priority_reason = (
                    f"Low web search frequency: {count} student "
                    f"inquir{'ies' if count > 1 else 'y'} triggered external search (Threshold: <4 searches)."
                )

            issues.append(
                SynthesizedGapIssue(
                    id=f"web-cluster-{idx + 1}-{matched_web[0].id[:8]}",
                    source="web_search",
                    issue_title=title,
                    sample_question=matched_web[0].question,
                    unit_number=unit.unit_number if unit else None,
                    unit_label=unit_label,
                    unit_title=unit_title,
                    category_key="telemetry",
                    category_label=CATEGORY_LABELS["telemetry"],
                    priority=priority,
                    priority_reason=priority_reason,
                    proposed_resolution=resolution,
                    ticket_count=0,
                    web_query_count=count,
                    student_count=student_count,
                    ticket_ids=[],
                )
            )

    # 4. Deterministic fallback for any unassigned tickets (e.g. pytest or omitted by AI)
    unassigned_tickets = [tk for tk in ticket_records if tk.id not in assigned_ticket_ids]
    if unassigned_tickets:
        fallback_groups: dict[tuple[str, CategoryKey, int | None], list[TicketRecord]] = {}
        for tk in unassigned_tickets:
            is_ext = is_external_language_or_off_scope(tk.question, course_name, units)
            cat_key = (
                tk.explicit_category
                or ("enrichment" if is_ext else infer_category_from_text(tk.question))
            )
            if cat_key == "telemetry":
                cat_key = "others"
            norm_key = " ".join(_extract_tokens(tk.question)[:5]) or tk.id[:8]
            unit_num = tk.unit_hint.unit_number if tk.unit_hint else None
            fallback_groups.setdefault((norm_key, cat_key, unit_num), []).append(tk)

        for (_, cat_key, unit_num), group_tickets in fallback_groups.items():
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
            student_count = max(1, len({tk.student_id for tk in group_tickets}))
            priority = _default_priority_for_category(cat_key)
            if cat_key == "enrichment":
                priority = "Medium" if ticket_count >= 3 else "Info"
            elif ticket_count >= 3 and priority in ("Medium", "Low"):
                priority = "High"

            priority_reason = (
                f"{ticket_count} tickets reported across {student_count} "
                f"student{'s' if student_count > 1 else ''}. Trending topic."
                if ticket_count > 1
                else f"Ticket #{latest.id[:8]} • {latest.student_name} ({latest.status})."
            )

            issues.append(
                SynthesizedGapIssue(
                    id=latest.id,
                    source="ticket",
                    issue_title=title,
                    sample_question=latest.question,
                    unit_number=unit.unit_number if unit else None,
                    unit_label=unit_label,
                    unit_title=unit_title,
                    category_key=cat_key,
                    category_label=CATEGORY_LABELS[cat_key],
                    priority=priority,
                    priority_reason=priority_reason,
                    proposed_resolution=resolution,
                    ticket_count=ticket_count,
                    web_query_count=0,
                    student_count=student_count,
                    ticket_ids=[tk.id for tk in group_tickets],
                )
            )

    # 5. Deterministic fallback for any unassigned in-scope web-fallback turns
    unassigned_web = [
        w
        for w in web_records
        if w.id not in covered_web_ids and w.id not in ignored_web_ids
    ]
    if unassigned_web:
        web_groups: dict[tuple[str, int | None], list[WebTurnRecord]] = {}
        for w in unassigned_web:
            norm_key = " ".join(_extract_tokens(w.question)[:5]) or w.id[:8]
            unit = web_unit_override.get(w.id, w.unit_hint)
            unit_num = unit.unit_number if unit else None
            web_groups.setdefault((norm_key, unit_num), []).append(w)

        for idx, ((_, unit_num), group_web) in enumerate(web_groups.items()):
            unit = (
                units_by_num.get(unit_num)
                if unit_num is not None
                else (group_web[0].unit_hint or default_unit)
            )
            unit_label = unit.unit_label if unit else "General"
            unit_title = unit.unit_title if unit else None
            title = _clean_question_to_title(group_web[0].question)
            resolution = _default_proposed_resolution("telemetry", unit_label, unit_title, title)
            count = len(group_web)
            student_count = max(1, len({w.user_id for w in group_web if w.user_id}))
            if count >= 10:
                priority = "High"
                priority_reason = (
                    f"High web search reliance: {count} student inquiries triggered external "
                    "web search (Threshold: ≥10 searches)."
                )
            elif count >= 4:
                priority = "Medium"
                priority_reason = (
                    f"Moderate web search reliance: {count} student inquiries triggered external "
                    "web search (Threshold: 4–9 searches)."
                )
            else:
                priority = "Low"
                priority_reason = (
                    f"Low web search frequency: {count} student "
                    f"inquir{'ies' if count > 1 else 'y'} triggered external search (Threshold: <4 searches)."
                )

            issues.append(
                SynthesizedGapIssue(
                    id=f"web-fallback-{idx + 1}-{group_web[0].id[:8]}",
                    source="web_search",
                    issue_title=title,
                    sample_question=group_web[0].question,
                    unit_number=unit.unit_number if unit else None,
                    unit_label=unit_label,
                    unit_title=unit_title,
                    category_key="telemetry",
                    category_label=CATEGORY_LABELS["telemetry"],
                    priority=priority,
                    priority_reason=priority_reason,
                    proposed_resolution=resolution,
                    ticket_count=0,
                    web_query_count=count,
                    student_count=student_count,
                    ticket_ids=[],
                )
            )

    # Sort issues: Priority -> impact count -> unit
    issues.sort(
        key=lambda item: (
            _PRIORITY_ORDER.get(item.priority, 9),
            -max(item.ticket_count, item.web_query_count, 1),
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
