"""Unit tests for dynamic, course-agnostic Content Gap synthesis (AI-91)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models.chat import ChatMessage, ChatSession, ChatWebConsent
from app.models.course import Class, Enrollment
from app.models.document import Document, SyllabusUnit
from app.models.ticket import Ticket
from app.models.user import Role, User
from app.services import content_gap_service, content_gap_synthesis


@pytest.fixture()
def python_class_db():
    """In-memory DB seeded with a Python course containing 4 syllabus units."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()

    trainer_role = Role(name="TRAINER")
    student_role = Role(name="STUDENT")
    session.add_all([trainer_role, student_role])
    session.flush()

    trainer = User(role_id=trainer_role.id, email="trainer@py.edu", full_name="Trainer Py")
    session.add(trainer)
    session.flush()

    clazz = Class(
        trainer_id=trainer.id,
        code="PY-AI101",
        name="Python for Applied AI",
        semester="1",
        academic_year="2026-2027",
    )
    session.add(clazz)
    session.flush()

    students: list[User] = []
    for idx in range(3):
        st = User(
            role_id=student_role.id,
            email=f"st{idx}@py.edu",
            full_name=f"Student {idx + 1}",
        )
        session.add(st)
        session.flush()
        session.add(Enrollment(class_id=clazz.id, student_id=st.id, status="ACTIVE"))
        students.append(st)

    syllabus_doc = Document(
        class_id=clazz.id,
        uploaded_by=trainer.id,
        file_name="python_syllabus.pdf",
        file_type="pdf",
        mime_type="application/pdf",
        status="indexed",
        is_syllabus=True,
    )
    session.add(syllabus_doc)
    session.flush()

    unit_specs = [
        (1, "Introduction to AI", "Supervised learning, ML vs DL, scikit-learn basics"),
        (2, "RAG Foundation", "Embeddings, chunking, Qdrant vector database, retrieval"),
        (3, "Final Exam", "Mock exam, grading rubric, open-book policy"),
        (4, "Final Project", "FastAPI streaming SSE, Docker deployment, citations"),
    ]
    for num, title, outline in unit_specs:
        session.add(
            SyllabusUnit(
                class_id=clazz.id,
                document_id=syllabus_doc.id,
                unit_number=num,
                unit_title=title,
                content=outline,
                topic_outline=outline,
            )
        )

    rag_slide = Document(
        class_id=clazz.id,
        uploaded_by=trainer.id,
        file_name="unit2_rag.pdf",
        file_type="pdf",
        mime_type="application/pdf",
        status="indexed",
        syllabus_document_id=syllabus_doc.id,
        syllabus_unit_number=2,
    )
    session.add(rag_slide)
    session.commit()

    session.info.update(
        class_id=clazz.id,
        students=students,
        rag_doc_id=str(rag_slide.id),
    )
    yield session
    content_gap_service.clear_dashboard_cache(clazz.id)
    session.close()


def test_trivial_filter_never_drops_python_or_hi_substrings():
    """Valid Python/Vietnamese questions with 'python' or 'hi' substrings must be kept."""
    assert content_gap_synthesis.is_trivial_inquiry("hi") is True
    assert content_gap_synthesis.is_trivial_inquiry("Xin chào!") is True
    assert content_gap_synthesis.is_trivial_inquiry("test") is True
    assert content_gap_synthesis.is_trivial_inquiry("ok") is True

    # Previously broken by substring 'python' and 'hi' checks
    assert (
        content_gap_synthesis.is_trivial_inquiry(
            "Khi nào thì dùng Precision thay vì Accuracy trong bài học Python AI?"
        )
        is False
    )
    assert (
        content_gap_synthesis.is_trivial_inquiry(
            "Which architecture is better for machine learning pipelines in Python?"
        )
        is False
    )
    assert (
        content_gap_synthesis.is_trivial_inquiry(
            "Thầy cô cho em hỏi lịch thi Final Exam ạ?"
        )
        is False
    )


def test_real_syllabus_units_and_no_fake_cpp_rows(python_class_db):
    """Empty chat + real Python tickets produce real 4 units & synthesized issues (no fake C++)."""
    db = python_class_db
    class_id = db.info["class_id"]
    students = db.info["students"]

    # Add 2 active tickets and 1 resolved ticket
    db.add(
        Ticket(
            class_id=class_id,
            student_id=students[0].id,
            question="Khi upsert vector vào Qdrant trong bài RAG Foundation bị lỗi dimension mismatch 768 vs 1536",
            status="OPEN",
            category="debugging",
        )
    )
    db.add(
        Ticket(
            class_id=class_id,
            student_id=students[1].id,
            question="Thầy/cô cho em hỏi Final Exam Unit 3 có được open-book không ạ?",
            status="ANSWERED",
            category="others",
        )
    )
    db.add(
        Ticket(
            class_id=class_id,
            student_id=students[2].id,
            question="Resolved ticket should be excluded",
            status="RESOLVED",
            category="theory",
        )
    )
    db.commit()

    resp = content_gap_service.compute_content_gap_dashboard(db, class_id, force_refresh=True)

    assert resp.has_real_data is True
    assert [u.unit_label for u in resp.unit_metrics] == ["Unit 1", "Unit 2", "Unit 3", "Unit 4"]
    assert [u.unit_title for u in resp.unit_metrics] == [
        "Introduction to AI",
        "RAG Foundation",
        "Final Exam",
        "Final Project",
    ]
    # Only the 2 active tickets appear; no fake C++ rows
    assert len(resp.issues) == 2
    assert all("C++" not in issue.issue_title for issue in resp.issues)

    by_cat = {issue.category_key: issue for issue in resp.issues}
    assert by_cat["debugging"].unit_label == "Unit 2"
    assert by_cat["debugging"].unit_title == "RAG Foundation"
    assert "Unit 2 (RAG Foundation)" in by_cat["debugging"].proposed_resolution
    assert by_cat["others"].unit_label == "Unit 3"
    assert by_cat["others"].unit_title == "Final Exam"


def test_ai_synthesis_distills_vietnamese_to_english_and_escalates_trending_tickets(
    python_class_db, monkeypatch
):
    """Batched AI synthesis produces concise English titles, tailored resolutions, and clusters duplicates."""
    db = python_class_db
    class_id = db.info["class_id"]
    students = db.info["students"]
    now = datetime.now(UTC)

    # 3 active tickets about the same chunking issue from 3 students -> should cluster & escalate to High
    for idx in range(3):
        db.add(
            Ticket(
                class_id=class_id,
                student_id=students[idx].id,
                question=f"Thầy ơi nên chọn chunk_size và chunk_overlap bao nhiêu trong RAG Foundation? ({idx})",
                status="OPEN",
                category="materials",
            )
        )

    # 1 material chat turn citing Unit 2 RAG slide + 1 web-fallback chat turn about Final Project SSE
    chat = ChatSession(user_id=students[0].id, class_id=class_id, title="RAG & Project")
    db.add(chat)
    db.flush()

    u1 = ChatMessage(
        session_id=chat.id,
        role="USER",
        content="Kiến trúc hệ thống RAG gồm thành phần nào?",
        created_at=now,
    )
    db.add(u1)
    db.flush()
    db.add(
        ChatMessage(
            session_id=chat.id,
            role="ASSISTANT",
            content="RAG gồm ingestion, retrieval và generation.",
            parent_message_id=u1.id,
            citations=[{"document_id": db.info["rag_doc_id"]}],
            created_at=now,
        )
    )

    u2 = ChatMessage(
        session_id=chat.id,
        role="USER",
        content="Hướng dẫn làm API streaming SSE bằng FastAPI cho Final Project trong Python",
        created_at=now,
    )
    db.add(u2)
    db.flush()
    c2 = ChatMessage(
        session_id=chat.id,
        role="ASSISTANT",
        content="I could not find enough evidence in this class's materials to answer that.",
        parent_message_id=u2.id,
        excluded_from_context=True,
        created_at=now,
    )
    db.add(c2)
    db.flush()
    w2 = ChatMessage(
        session_id=chat.id,
        role="ASSISTANT",
        content="Use FastAPI StreamingResponse with text/event-stream.",
        parent_message_id=c2.id,
        used_web_search=True,
        created_at=now,
    )
    db.add(w2)
    db.flush()
    db.add(
        ChatWebConsent(
            user_id=students[0].id,
            class_id=class_id,
            session_id=chat.id,
            assistant_message_id=c2.id,
            web_message_id=w2.id,
            scope_kind="full",
            question=u2.content,
            query_text=u2.content,
            scope_segments=[u2.content],
            status="consumed",
            expires_at=now,
            consumed_at=now,
        )
    )
    db.commit()

    mocked_ai = {
        "ticket_clusters": [
            {
                "ticket_refs": ["T1", "T2", "T3"],
                "related_web_refs": [],
                "issue_title": "Optimal chunk_size and chunk_overlap selection for RAG PDFs",
                "unit_number": 2,
                "category_key": "materials",
                "priority": "Medium",
                "proposed_resolution": (
                    "Add a chunking parameter guide with recommended chunk_size and overlap "
                    "benchmarks for Vietnamese PDFs to Unit 2 lecture notes."
                ),
            }
        ],
        "web_clusters": [
            {
                "web_refs": ["W1"],
                "issue_title": "FastAPI Server-Sent Events (SSE) streaming setup for RAG APIs",
                "unit_number": 4,
                "priority": "Medium",
                "proposed_resolution": (
                    "Include a runnable FastAPI StreamingResponse SSE template in the Unit 4 "
                    "Final Project starter repository."
                ),
            }
        ],
        "web_unit_map": {"W1": 4},
    }

    monkeypatch.setattr(
        content_gap_synthesis,
        "_synthesize_issues_ai",
        lambda **kwargs: mocked_ai,
    )

    resp = content_gap_service.compute_content_gap_dashboard(db, class_id, force_refresh=True)

    # Check unit metrics: Unit 2 has 1 material answer (via citation), Unit 4 has 1 web fallback
    metrics_by_num = {m.unit_number: m for m in resp.unit_metrics}
    assert metrics_by_num[2].material_answers == 1
    assert metrics_by_num[2].web_fallbacks == 0
    assert metrics_by_num[4].web_fallbacks == 1
    assert metrics_by_num[4].material_answers == 0

    assert len(resp.issues) == 2
    ticket_issue = next(i for i in resp.issues if i.source == "ticket")
    assert ticket_issue.issue_title == "Optimal chunk_size and chunk_overlap selection for RAG PDFs"
    assert ticket_issue.ticket_count == 3
    assert ticket_issue.student_count == 3
    assert ticket_issue.priority == "High"  # Escalated from Medium because ticket_count >= 3
    assert ticket_issue.category_key == "materials"
    assert ticket_issue.unit_label == "Unit 2"
    assert "chunking parameter guide" in ticket_issue.proposed_resolution

    web_issue = next(i for i in resp.issues if i.source == "web_search")
    assert web_issue.issue_title == "FastAPI Server-Sent Events (SSE) streaming setup for RAG APIs"
    assert web_issue.unit_label == "Unit 4"
    assert web_issue.category_key == "telemetry"
    assert web_issue.web_query_count == 1
    assert web_issue.priority == "Low"  # Telemetry threshold: 1-3 -> Low
    assert "StreamingResponse SSE template" in web_issue.proposed_resolution


def test_cache_auto_invalidates_when_ticket_resolved(python_class_db):
    """Resolving a ticket immediately updates the cached dashboard response."""
    db = python_class_db
    class_id = db.info["class_id"]
    student = db.info["students"][0]

    tk = Ticket(
        class_id=class_id,
        student_id=student.id,
        question="How to configure Docker networking for Qdrant in Final Project?",
        status="OPEN",
        category="debugging",
    )
    db.add(tk)
    db.commit()

    first = content_gap_service.compute_content_gap_dashboard(db, class_id, force_refresh=False)
    assert len(first.issues) == 1

    # Resolve the ticket and call WITHOUT force_refresh -> fingerprint must bust cache
    tk.status = "RESOLVED"
    db.commit()

    second = content_gap_service.compute_content_gap_dashboard(db, class_id, force_refresh=False)
    assert len(second.issues) == 0


def test_json_extraction_in_ai_invoker(python_class_db, monkeypatch):
    """Verify _synthesize_issues_ai parses JSON wrapped in markdown fences."""
    db = python_class_db
    units = content_gap_synthesis.load_class_units(db, db.info["class_id"])
    tickets = [
        content_gap_synthesis.TicketRecord(
            id=str(uuid.uuid4()),
            student_id=str(uuid.uuid4()),
            student_name="Student 1",
            status="OPEN",
            question="Lỗi kết nối Qdrant Docker trong Final Project",
            explicit_category="debugging",
            document_ids=(),
            unit_hint=units[3],
        )
    ]

    payload = {
        "ticket_clusters": [
            {
                "ticket_refs": ["T1"],
                "related_web_refs": [],
                "issue_title": "Qdrant Docker Compose connection refused error in Final Project",
                "unit_number": 4,
                "category_key": "debugging",
                "priority": "High",
                "proposed_resolution": "Add a Docker Compose service-hostname networking guide to Unit 4 setup instructions.",
            }
        ],
        "web_clusters": [],
        "web_unit_map": {},
    }

    monkeypatch.setattr(content_gap_synthesis.sys, "modules", {})
    monkeypatch.setattr(
        content_gap_synthesis,
        "_invoke_synthesis_llm",
        lambda _db, _sys, _usr: f"```json\n{json.dumps(payload)}\n```",
    )

    result = content_gap_synthesis._synthesize_issues_ai(
        db=db,
        course_name="Python for Applied AI",
        units=units,
        tickets=tickets,
        web_turns=[],
    )
    assert result is not None
    assert result["ticket_clusters"][0]["issue_title"] == payload["ticket_clusters"][0]["issue_title"]


def test_course_aware_external_language_filtering(python_class_db):
    """Cross-language/external web fallbacks are skipped, while in-scope comparisons stay."""
    db = python_class_db
    class_id = db.info["class_id"]
    students = db.info["students"]
    units = content_gap_synthesis.load_class_units(db, class_id)

    # In a Python course: Python is IN-SCOPE, Rust/Java/C++ are EXTERNAL
    assert (
        content_gap_synthesis.is_external_language_or_off_scope(
            "So sánh RAG và Fine-tuning khi làm dự án AI bằng Python",
            "Python for Applied AI",
            units,
        )
        is False
    )
    assert (
        content_gap_synthesis.is_external_language_or_off_scope(
            "So sánh Python với Rust và Java về hiệu năng runtime",
            "Python for Applied AI",
            units,
        )
        is True
    )

    # In a C++ course: C++ is IN-SCOPE, Python/Go/Java are EXTERNAL
    cpp_units = [
        content_gap_synthesis.UnitDescriptor(1, "Unit 1", "C++ Fundamentals", "Pointers, loops"),
    ]
    assert (
        content_gap_synthesis.is_external_language_or_off_scope(
            "So sánh pointer và reference trong C++",
            "C++ Programming Language",
            cpp_units,
        )
        is False
    )
    assert (
        content_gap_synthesis.is_external_language_or_off_scope(
            "So sánh hiệu năng C++ với Python và Go",
            "C++ Programming Language",
            cpp_units,
        )
        is True
    )

    # End-to-end check on Python class:
    # - 1 external web fallback (Python vs Java/Rust) -> MUST BE IGNORED
    # - 1 in-scope web fallback (RAG vs Fine-tuning in Python) -> MUST BE KEPT
    # - 1 explicit ticket asking about Java -> KEPT as enrichment/Info with no-syllabus-update resolution
    now = datetime.now(UTC)
    chat = ChatSession(user_id=students[0].id, class_id=class_id, title="Comparisons")
    db.add(chat)
    db.flush()

    for q_text in (
        "So sánh Python với Java và Rust về quản lý bộ nhớ",
        "So sánh RAG và Fine-tuning trong bài Unit 2 RAG Foundation bằng Python",
    ):
        u_msg = ChatMessage(session_id=chat.id, role="USER", content=q_text, created_at=now)
        db.add(u_msg)
        db.flush()
        c_msg = ChatMessage(
            session_id=chat.id,
            role="ASSISTANT",
            content="I could not find enough evidence in this class's materials to answer that.",
            parent_message_id=u_msg.id,
            excluded_from_context=True,
            created_at=now,
        )
        db.add(c_msg)
        db.flush()
        w_msg = ChatMessage(
            session_id=chat.id,
            role="ASSISTANT",
            content="Web answer",
            parent_message_id=c_msg.id,
            used_web_search=True,
            created_at=now,
        )
        db.add(w_msg)
        db.flush()
        db.add(
            ChatWebConsent(
                user_id=students[0].id,
                class_id=class_id,
                session_id=chat.id,
                assistant_message_id=c_msg.id,
                web_message_id=w_msg.id,
                scope_kind="full",
                question=q_text,
                query_text=q_text,
                scope_segments=[q_text],
                status="consumed",
                expires_at=now,
                consumed_at=now,
            )
        )

    db.add(
        Ticket(
            class_id=class_id,
            student_id=students[1].id,
            question="Thầy ơi ngôn ngữ Java có dùng để làm RAG tốt hơn không?",
            status="OPEN",
            category=None,
        )
    )
    db.commit()

    resp = content_gap_service.compute_content_gap_dashboard(db, class_id, force_refresh=True)

    web_issues = [i for i in resp.issues if i.source == "web_search"]
    assert len(web_issues) == 1
    assert "RAG" in web_issues[0].issue_title
    assert "Java" not in web_issues[0].issue_title and "Rust" not in web_issues[0].issue_title

    # Unit 2 web fallback count is 1 (the external Java/Rust query was excluded from Missing Coverage)
    total_chart_web = sum(m.web_fallbacks for m in resp.unit_metrics)
    assert total_chart_web == 1

    # Explicit student ticket is kept as Extended Knowledge (Info) without telling teacher to update syllabus
    ticket_issues = [i for i in resp.issues if i.source == "ticket"]
    assert len(ticket_issues) == 1
    assert ticket_issues[0].category_key == "enrichment"
    assert ticket_issues[0].priority == "Info"
    assert "no core syllabus update needed" in ticket_issues[0].proposed_resolution.lower()


def test_generic_cross_language_and_meta_file_filters():
    """Generic cross-language comparisons and syllabus file-listing prompts are filtered."""
    cpp_units = [
        content_gap_synthesis.UnitDescriptor(1, "Unit 1", "C++ Fundamentals", "Pointers, memory"),
    ]
    assert (
        content_gap_synthesis.is_external_language_or_off_scope(
            "How does memory management work in C++ compared to higher-level languages?",
            "C++ Programming Language",
            cpp_units,
        )
        is True
    )
    assert (
        content_gap_synthesis.is_external_language_or_off_scope(
            "So sánh quản lý bộ nhớ với các ngôn ngữ bậc cao khác",
            "C++ Programming Language",
            cpp_units,
        )
        is True
    )
    assert (
        content_gap_synthesis.is_meta_file_inquiry(
            "Could you explain more about the contents in 'Cpp_Programming_Syllabus.xlsx'?"
        )
        is True
    )
    assert (
        content_gap_synthesis.is_meta_file_inquiry(
            "How do new and delete operators work in C++?"
        )
        is False
    )

