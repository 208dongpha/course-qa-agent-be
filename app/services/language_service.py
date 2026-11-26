"""Language detection and prompt enforcement service for Educational RAG.

Provides zero-latency, deterministic language classification between Vietnamese ('vi')
and English ('en'), and enforces strict language adherence on LLM prompts to eliminate
conversational priming / language drift across multi-turn sessions.
"""

from __future__ import annotations

import re

from langchain_core.messages import HumanMessage, SystemMessage

_VI_DIACRITICS = set(
    "àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ"
    "ÀÁẢÃẠĂẰẮẲẴẶÂẦẤẨẪẬÈÉẺẼẸÊỀẾỂỄỆÌÍỈĨỊÒÓỎÕỌÔỒỐỔỖỘƠỜỚỞỠỢÙÚỦŨỤƯỪỨỬỮỰỲÝỶỸỴĐ"
)

_VI_WORDS = {
    "la", "gi", "sao", "tai", "nhu", "the", "nao", "khong", "co", "duoc",
    "cho", "ve", "cua", "va", "trong", "khi", "de", "di", "ban", "toi", "minh",
    "giup", "voi", "hoc", "bai", "tai_lieu", "chuong", "phan", "lop", "thay",
    "em", "anh", "chi", "con", "cai", "nay", "do", "kia", "tai_sao", "lam",
    "nen", "phai", "biet", "chua", "roi", "rat", "qua", "hon", "nhat", "v",
    "dc", "ko", "k", "vs", "lieu", "co_the", "nhung", "ma", "chac", "kiem_tra",
    "chay", "he", "thong", "boi", "mat", "danh", "sach", "trang", "chuong_trinh",
}

_EN_WORDS = {
    "what", "why", "how", "when", "where", "which", "who", "whom", "whose",
    "is", "are", "was", "were", "be", "been", "being", "have", "has", "had",
    "do", "does", "did", "can", "could", "should", "would", "will", "shall",
    "may", "might", "must", "the", "a", "an", "this", "that", "these", "those",
    "in", "on", "at", "to", "for", "from", "with", "by", "about", "against",
    "between", "into", "through", "during", "before", "after", "above", "below",
    "and", "or", "but", "if", "because", "as", "until", "while", "of", "than",
    "explain", "difference", "compare", "summary", "summarize", "describe", "show",
    "please", "help", "tell", "give", "write", "code", "example", "faster",
    "pitfalls", "practices", "regarding", "advantages", "disadvantages", "overview",
    "best", "better", "memory", "compile", "compiler", "runtime", "performance",
}


def detect_query_language(text: str) -> str:
    """Detect whether user query is Vietnamese ('vi') or English ('en')."""
    if not text:
        return "en"
    if any(c in _VI_DIACRITICS for c in text):
        return "vi"
    words = re.findall(r"[a-zA-Z]+", text.lower())
    if not words:
        return "en"
    vi_count = sum(1 for w in words if w in _VI_WORDS)
    en_count = sum(1 for w in words if w in _EN_WORDS)
    if vi_count > en_count:
        return "vi"
    if en_count > vi_count:
        return "en"
    return "en"


def is_vietnamese(text: str) -> bool:
    """Convenience boolean check for Vietnamese queries."""
    return detect_query_language(text) == "vi"


FIXED_MESSAGES: dict[str, dict[str, str]] = {
    "out_of_scope_tech": {
        "en": (
            "This question appears to be outside the scope of this class "
            "(related to other technology). Please ask a question related to {class_name}."
        ),
        "vi": (
            "Câu hỏi này có vẻ nằm ngoài phạm vi của lớp học này "
            "(liên quan đến một công nghệ khác). Vui lòng đặt câu hỏi liên quan đến {class_name}."
        ),
    },
    "out_of_scope_general": {
        "en": (
            "This question appears to be outside the scope of this class. "
            "Please ask a question related to the course subject."
        ),
        "vi": (
            "Câu hỏi này có vẻ nằm ngoài phạm vi của lớp học này. "
            "Vui lòng đặt câu hỏi liên quan đến môn học."
        ),
    },
    "no_course_evidence": {
        "en": (
            "I could not find enough supporting information in this class's "
            "indexed documents. Please rephrase your question or ask your trainer "
            "to add the material."
        ),
        "vi": (
            "Tôi không tìm thấy đủ thông tin hỗ trợ trong tài liệu đã được lập chỉ mục "
            "của lớp này. Vui lòng diễn đạt lại câu hỏi hoặc đề nghị giảng viên bổ sung tài liệu."
        ),
    },
    "strict_no_course_evidence": {
        "en": (
            "I could not find enough evidence in this class's materials to answer "
            "that. You can accept a web search for the full question if you want me "
            "to look outside the course materials."
        ),
        "vi": (
            "Tôi không tìm thấy đủ bằng chứng trong tài liệu của lớp này để trả lời "
            "câu hỏi đó. Bạn có thể đồng ý tìm kiếm trên web cho toàn bộ câu hỏi nếu "
            "muốn tôi tìm ngoài tài liệu khóa học."
        ),
    },
    "no_source": {
        "en": (
            "I could not find this question in your class materials, and the Internet "
            "search agent did not return a usable source. Please rephrase the question "
            "or ask your trainer to add the missing material."
        ),
        "vi": (
            "Tôi không tìm thấy câu hỏi này trong tài liệu của lớp, và tìm kiếm Internet "
            "không trả về nguồn phù hợp. Vui lòng diễn đạt lại câu hỏi hoặc đề nghị "
            "giảng viên bổ sung tài liệu còn thiếu."
        ),
    },
    "no_class_documents": {
        "en": "The instructor has not uploaded any materials for this course yet.",
        "vi": "Giáo viên chưa tải tài liệu nào cho khóa học này.",
    },
    "generation_error": {
        "en": "The answer could not be generated. Please try again.",
        "vi": "Không thể tạo câu trả lời. Vui lòng thử lại.",
    },
    "timeout_error": {
        "en": "The answer timed out. Please try again.",
        "vi": "Câu trả lời đã hết thời gian chờ. Vui lòng thử lại.",
    },
    "strict_generation_error": {
        "en": "The course-material answer could not be validated. Please try again.",
        "vi": "Câu trả lời từ tài liệu khóa học không thể được xác thực. Vui lòng thử lại.",
    },
    "model_unavailable": {
        "en": "The AI model is temporarily unavailable. Please try again in a moment.",
        "vi": "Mô hình AI tạm thời không khả dụng. Vui lòng thử lại sau ít phút.",
    },
    "web_consent_error": {
        "en": "The web answer could not be completed. Please try again.",
        "vi": "Không thể hoàn tất câu trả lời từ web. Vui lòng thử lại.",
    },
    "web_consent_timeout": {
        "en": "The web answer timed out. Please try again.",
        "vi": "Câu trả lời từ web đã hết thời gian chờ. Vui lòng thử lại.",
    },
}


def localized_fixed_message(key: str, query: str, **values: str) -> str:
    """Render one fixed user-facing message in the query's language."""
    language = detect_query_language(query)
    template = FIXED_MESSAGES[key].get(language) or FIXED_MESSAGES[key]["en"]
    return template.format(**values)


def is_fixed_fallback_answer(text: str, *keys: str) -> bool:
    """True when text is one of the localized fixed fallback answers."""
    return any(
        text == message
        for key in keys
        for message in FIXED_MESSAGES[key].values()
    )


def enforce_language(
    messages: list[SystemMessage | HumanMessage],
    query_lang: str,
) -> None:
    """Prepend/append strict language directives to system and user prompts.

    This breaks autoregressive conversational priming (e.g. continuing in Vietnamese
    when the conversation history was in Vietnamese but the current query is in English).
    """
    if not messages:
        return

    if query_lang == "vi":
        vi_system = (
            "\n\n### YÊU CẦU NGÔN NGỮ BẮT BUỘC (CRITICAL LANGUAGE MANDATE):\n"
            "Câu hỏi của người dùng bằng TIẾNG VIỆT.\n"
            "Bạn PHẢI trả lời hoàn toàn bằng TIẾNG VIỆT tự nhiên, chuẩn xác và dễ hiểu.\n"
            "Giữ nguyên các thuật ngữ kỹ thuật, từ khóa code, tên thư viện và cú pháp lập trình bằng tiếng Anh chuẩn.\n"
            "Tuyệt đối không trả lời toàn bộ bài bằng tiếng Anh."
        )
        vi_user = (
            "\n\n[YÊU CẦU NGÔN NGỮ BẮT BUỘC: Câu hỏi bằng TIẾNG VIỆT. "
            "Trả lời hoàn toàn bằng TIẾNG VIỆT (giữ nguyên thuật ngữ kỹ thuật/code).]"
        )
        if isinstance(messages[0], SystemMessage):
            messages[0] = SystemMessage(content=str(messages[0].content) + vi_system)
        if isinstance(messages[-1], HumanMessage):
            messages[-1] = HumanMessage(content=str(messages[-1].content) + vi_user)
    else:
        en_system = (
            "\n\n### CRITICAL LANGUAGE MANDATE:\n"
            "The user's question is in ENGLISH.\n"
            "You MUST respond 100% in ENGLISH.\n"
            "DO NOT output Vietnamese words, phrases, or boilerplates (such as 'Dựa trên...', 'không có thông tin chi tiết', etc.), "
            "regardless of what language was used in the previous conversation history or retrieved materials.\n"
            "Every explanation, heading, table, and sentence MUST be in fluent English."
        )
        en_user = (
            "\n\n[MANDATORY LANGUAGE INSTRUCTION: The question is in ENGLISH. "
            "Answer 100% in ENGLISH only. Do NOT use Vietnamese.]"
        )
        if isinstance(messages[0], SystemMessage):
            messages[0] = SystemMessage(content=str(messages[0].content) + en_system)
        if isinstance(messages[-1], HumanMessage):
            messages[-1] = HumanMessage(content=str(messages[-1].content) + en_user)

