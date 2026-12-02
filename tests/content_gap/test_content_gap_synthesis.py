"""Unit tests for dynamic, course-agnostic Content Gap synthesis (AI-91)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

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

    initial_upload_time = datetime.now(UTC) - timedelta(days=30)
    rag_slide = Document(
        class_id=clazz.id,
        uploaded_by=trainer.id,
        file_name="unit2_rag.pdf",
        file_type="pdf",
        mime_type="application/pdf",
        status="indexed",
        syllabus_document_id=syllabus_doc.id,
        syllabus_unit_number=2,
        created_at=initial_upload_time,
        updated_at=initial_upload_time,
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

    # Isolated 1-off web search is counted in Unit 4 chart metrics, but suppressed
    # from the action table so teachers are not nagged to update materials after 1 search.
    assert len(resp.issues) == 1
    ticket_issue = resp.issues[0]
    assert ticket_issue.source == "ticket"
    assert ticket_issue.issue_title == "Optimal chunk_size and chunk_overlap selection for RAG PDFs"
    assert ticket_issue.ticket_count == 3
    assert ticket_issue.student_count == 3
    assert ticket_issue.priority == "High"  # Escalated from Medium because ticket_count >= 3
    assert ticket_issue.category_key == "materials"
    assert ticket_issue.unit_label == "Unit 2"
    assert "chunking parameter guide" in ticket_issue.proposed_resolution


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

    # Single isolated in-scope web fallback is suppressed from the action table (below threshold),
    # while still counted accurately in Unit 2 chart telemetry (and external Java/Rust is excluded).
    web_issues = [i for i in resp.issues if i.source == "web_search"]
    assert len(web_issues) == 0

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


def _add_web_turn(
    db,
    *,
    class_id: uuid.UUID,
    student_id: uuid.UUID,
    question: str,
    created_at: datetime,
) -> None:
    chat = ChatSession(user_id=student_id, class_id=class_id, title="Test Session")
    db.add(chat)
    db.flush()
    u_msg = ChatMessage(session_id=chat.id, role="USER", content=question, created_at=created_at)
    db.add(u_msg)
    db.flush()
    c_msg = ChatMessage(
        session_id=chat.id,
        role="ASSISTANT",
        content="I could not find enough evidence in this class's materials to answer that.",
        parent_message_id=u_msg.id,
        excluded_from_context=True,
        created_at=created_at,
    )
    db.add(c_msg)
    db.flush()
    w_msg = ChatMessage(
        session_id=chat.id,
        role="ASSISTANT",
        content="Web answer",
        parent_message_id=c_msg.id,
        used_web_search=True,
        created_at=created_at,
    )
    db.add(w_msg)
    db.flush()
    db.add(
        ChatWebConsent(
            user_id=student_id,
            class_id=class_id,
            session_id=chat.id,
            assistant_message_id=c_msg.id,
            web_message_id=w_msg.id,
            scope_kind="full",
            question=question,
            query_text=question,
            scope_segments=[question],
            status="consumed",
            expires_at=created_at,
            consumed_at=created_at,
        )
    )


def test_adaptive_web_gap_thresholds_scale_with_class_size():
    """Thresholds enforce a safe small-class floor and scale up for large cohorts."""
    small = content_gap_synthesis.compute_web_gap_thresholds(enrolled_students=10)
    assert small.min_searches == 5
    assert small.min_students == 3

    medium = content_gap_synthesis.compute_web_gap_thresholds(enrolled_students=50)
    assert medium.min_searches == 8
    assert medium.min_students == 5

    large = content_gap_synthesis.compute_web_gap_thresholds(enrolled_students=100)
    assert large.min_searches == 15
    assert large.min_students == 10
    assert large.high_searches == 35
    assert large.high_students == 25


def test_web_search_dedup_and_consolidation_threshold(python_class_db):
    """Single-student spam is suppressed; multi-student related queries consolidate into 1 topic."""
    db = python_class_db
    class_id = db.info["class_id"]
    students = db.info["students"]
    now = datetime.now(UTC)

    # 1. Single student asks 6 times across 6 days about Unit 4 SSE -> student_count=1 < 3 -> suppressed!
    for day in range(6):
        _add_web_turn(
            db,
            class_id=class_id,
            student_id=students[0].id,
            question="FastAPI streaming SSE setup for Final Project",
            created_at=now - timedelta(days=day),
        )

    # 2. 3 distinct students ask 5 differently phrased (student-day) questions on Unit 2 Qdrant chunking
    #    -> consolidates into ONE shared topic crossing floor (5 dedup searches & 3 students)!
    chunking_queries = [
        (students[0].id, 0, "How to tune chunking overlap for Qdrant RAG retrieval?"),
        (students[0].id, 1, "Best chunking overlap size for Qdrant RAG embeddings?"),
        (students[1].id, 0, "Why does Qdrant RAG chunking lose context across pages?"),
        (students[1].id, 2, "Recommended Qdrant RAG chunking strategy for PDFs?"),
        (students[2].id, 0, "How does chunking overlap affect Qdrant RAG retrieval accuracy?"),
    ]
    for student_id, day_offset, q_text in chunking_queries:
        _add_web_turn(
            db,
            class_id=class_id,
            student_id=student_id,
            question=q_text,
            created_at=now - timedelta(days=day_offset),
        )
    db.commit()

    resp = content_gap_service.compute_content_gap_dashboard(db, class_id, force_refresh=True)

    # Left bar chart still records ALL in-scope web fallbacks accurately (Unit 4=6, Unit 2=5)
    metrics_by_num = {m.unit_number: m for m in resp.unit_metrics}
    assert metrics_by_num[4].web_fallbacks == 6
    assert metrics_by_num[2].web_fallbacks == 5

    # Action table suppresses single-student Unit 4 spam and surfaces ONE consolidated Unit 2 topic
    web_issues = [i for i in resp.issues if i.source == "web_search"]
    assert len(web_issues) == 1
    assert web_issues[0].unit_label == "Unit 2"
    assert web_issues[0].web_query_count == 5
    assert web_issues[0].student_count == 3
    assert web_issues[0].priority == "Low"


def test_large_cohort_suppresses_small_web_clusters(python_class_db):
    """In a 60-student class (threshold: >=9 searches & >=6 students), 5 searches / 3 students is suppressed."""
    db = python_class_db
    class_id = db.info["class_id"]
    students = db.info["students"]
    now = datetime.now(UTC)

    turns = [
        {
            "user_id": str(students[idx % 3].id),
            "answer_id": str(uuid.uuid4()),
            "question": "Qdrant vector chunking strategy for RAG Foundation",
            "answered_at": now - timedelta(days=idx),
            "is_web": True,
            "pedagogy": None,
            "document_ids": [],
        }
        for idx in range(5)
    ]

    # Small class (10 enrolled): 5 dedup searches / 3 students -> SURFACES
    _, small_issues, _ = content_gap_synthesis.build_unit_metrics_and_issues(
        db,
        class_id=class_id,
        course_name="Python for Applied AI",
        chat_turns=turns,
        enrolled_count=10,
    )
    assert len(small_issues) == 1

    # Large class (60 enrolled -> needs >=9 searches & >=6 students): 5/3 -> SUPPRESSED
    large_metrics, large_issues, _ = content_gap_synthesis.build_unit_metrics_and_issues(
        db,
        class_id=class_id,
        course_name="Python for Applied AI",
        chat_turns=turns,
        enrolled_count=60,
    )
    assert len(large_issues) == 0
    assert sum(m.web_fallbacks for m in large_metrics) == 5


def test_ticket_and_related_web_searches_consolidate_into_one_topic(python_class_db):
    """Related web searches merge directly into an active ticket's shared topic instead of duplicating rows."""
    db = python_class_db
    class_id = db.info["class_id"]
    students = db.info["students"]
    now = datetime.now(UTC)

    db.add(
        Ticket(
            class_id=class_id,
            student_id=students[0].id,
            question="Qdrant vector dimension mismatch error in RAG Foundation Unit 2",
            status="OPEN",
            category="debugging",
        )
    )
    _add_web_turn(
        db,
        class_id=class_id,
        student_id=students[1].id,
        question="How to fix Qdrant vector dimension mismatch in RAG Foundation?",
        created_at=now,
    )
    _add_web_turn(
        db,
        class_id=class_id,
        student_id=students[2].id,
        question="Why does Qdrant raise vector dimension mismatch during upsert?",
        created_at=now,
    )
    db.commit()

    resp = content_gap_service.compute_content_gap_dashboard(db, class_id, force_refresh=True)

    assert len(resp.issues) == 1
    issue = resp.issues[0]
    assert issue.source == "ticket"
    assert issue.ticket_count == 1
    assert issue.web_query_count == 2
    assert issue.student_count == 3
    assert "Consolidated topic" in issue.priority_reason


def test_single_student_high_volume_dual_trigger_and_anti_spam(python_class_db):
    """Branch 2 surfaces deep single-student struggle (>=8 searches & >=4 distinct questions or >=3 days)
    at Low priority, while blocking copy-paste spam of a single question on the same day.
    """
    db = python_class_db
    class_id = db.info["class_id"]
    student = db.info["students"][0]
    now = datetime.now(UTC)

    # Case A: Copy-paste spam (10 identical queries on the same day by 1 student) -> BLOCKED!
    spam_turns = [
        {
            "user_id": str(student.id),
            "answer_id": str(uuid.uuid4()),
            "question": "How to configure FastAPI streaming SSE for Final Project?",
            "answered_at": now,
            "is_web": True,
            "pedagogy": None,
            "document_ids": [],
        }
        for _ in range(10)
    ]
    _, spam_issues, _ = content_gap_synthesis.build_unit_metrics_and_issues(
        db,
        class_id=class_id,
        course_name="Python for Applied AI",
        chat_turns=spam_turns,
        enrolled_count=60,
    )
    assert len(spam_issues) == 0

    # Case B: Genuine deep struggle by 1 student (8 searches with 5 distinct questions on Unit 2)
    # -> SURFACES even in a 60-student class, capped at Low priority!
    deep_questions = [
        "How does Qdrant vector chunking overlap work in RAG Foundation?",
        "What is the best Qdrant vector chunking size for PDF documents?",
        "Why does Qdrant vector chunking lose paragraph context?",
        "How to fix Qdrant vector chunking recall drop in RAG Foundation?",
        "Should Qdrant vector chunking split by sentence or token count?",
        "How does Qdrant vector chunking overlap work in RAG Foundation?",
        "What is the best Qdrant vector chunking size for PDF documents?",
        "Why does Qdrant vector chunking lose paragraph context?",
    ]
    deep_turns = [
        {
            "user_id": str(student.id),
            "answer_id": str(uuid.uuid4()),
            "question": q_text,
            "answered_at": now,
            "is_web": True,
            "pedagogy": None,
            "document_ids": [],
        }
        for q_text in deep_questions
    ]
    _, deep_issues, _ = content_gap_synthesis.build_unit_metrics_and_issues(
        db,
        class_id=class_id,
        course_name="Python for Applied AI",
        chat_turns=deep_turns,
        enrolled_count=60,
    )
    assert len(deep_issues) == 1
    assert deep_issues[0].source == "web_search"
    assert deep_issues[0].priority == "Low"
    assert deep_issues[0].web_query_count == 8
    assert deep_issues[0].student_count == 1
    assert "1 student" in deep_issues[0].priority_reason


def test_uploading_new_unit_material_auto_clears_prior_web_gaps(python_class_db):
    """Uploading newer indexed material to Unit 2 automatically clears earlier Unit 2 web gaps."""
    db = python_class_db
    class_id = db.info["class_id"]
    students = db.info["students"]
    trainer = db.query(User).filter(User.email == "trainer@py.edu").first()
    syllabus_doc = db.query(Document).filter(Document.is_syllabus.is_(True)).first()
    assert trainer is not None and syllabus_doc is not None

    now = datetime.now(UTC)
    queries = [
        (students[0].id, 3, "How to tune chunking overlap for Qdrant RAG retrieval?"),
        (students[0].id, 2, "Best chunking overlap size for Qdrant RAG embeddings?"),
        (students[1].id, 3, "Why does Qdrant RAG chunking lose context across pages?"),
        (students[1].id, 1, "Recommended Qdrant RAG chunking strategy for PDFs?"),
        (students[2].id, 2, "How does chunking overlap affect Qdrant RAG retrieval accuracy?"),
    ]
    for student_id, days_ago, q_text in queries:
        _add_web_turn(
            db,
            class_id=class_id,
            student_id=student_id,
            question=q_text,
            created_at=now - timedelta(days=days_ago),
        )
    db.commit()

    before = content_gap_service.compute_content_gap_dashboard(db, class_id, force_refresh=True)
    assert len(before.issues) == 1
    assert before.issues[0].unit_label == "Unit 2"
    assert len(before.issues[0].sample_questions) >= 4

    # Teacher uploads an updated supplemental guide for Unit 2 right now -> should bust cache & clear old web gap
    db.add(
        Document(
            class_id=class_id,
            uploaded_by=trainer.id,
            file_name="unit2_chunking_supplement.pdf",
            file_type="pdf",
            mime_type="application/pdf",
            status="indexed",
            syllabus_document_id=syllabus_doc.id,
            syllabus_unit_number=2,
            created_at=now,
            updated_at=now,
        )
    )
    db.commit()

    after = content_gap_service.compute_content_gap_dashboard(db, class_id, force_refresh=False)
    assert len(after.issues) == 0
    # Historical left bar chart still preserves the 5 web fallbacks in the window
    metrics_by_num = {m.unit_number: m for m in after.unit_metrics}
    assert metrics_by_num[2].web_fallbacks == 5


def test_drilldown_ticket_items_and_frequency_sorting_before_ai_cap(python_class_db, monkeypatch):
    """Drill-down returns full ticket_items + sample_questions, and hot web queries sort before the 50-item AI cap."""
    db = python_class_db
    class_id = db.info["class_id"]
    students = db.info["students"]
    now = datetime.now(UTC)

    # 2 tickets on the same Unit 2 topic -> should consolidate with 2 ticket_items
    db.add(
        Ticket(
            class_id=class_id,
            student_id=students[0].id,
            question="Qdrant vector dimension mismatch error in Unit 2 RAG Foundation",
            status="OPEN",
            category="debugging",
        )
    )
    db.add(
        Ticket(
            class_id=class_id,
            student_id=students[1].id,
            question="Why does Qdrant throw vector dimension mismatch in Unit 2 RAG?",
            status="OPEN",
            category="debugging",
        )
    )
    db.commit()

    # Build 105 completely disjoint 1-off web topics + 1 hot topic asked 6 times across 3 students
    turns: list[dict] = []
    for idx in range(105):
        turns.append(
            {
                "user_id": str(students[0].id),
                "answer_id": str(uuid.uuid4()),
                "question": f"alpha{idx} beta{idx} gamma{idx} delta{idx} in Unit 1",
                "answered_at": now - timedelta(days=20),
                "is_web": True,
                "pedagogy": None,
                "document_ids": [],
            }
        )
    for idx in range(6):
        turns.append(
            {
                "user_id": str(students[idx % 3].id),
                "answer_id": str(uuid.uuid4()),
                "question": "Hot trending RAG hybrid search reranking pipeline in Unit 2",
                "answered_at": now - timedelta(hours=idx),
                "is_web": True,
                "pedagogy": None,
                "document_ids": [],
            }
        )

    captured_web_turns: list = []

    def fake_ai(**kwargs):
        captured_web_turns.extend(kwargs.get("web_turns") or [])

    monkeypatch.setattr(content_gap_synthesis, "_synthesize_issues_ai", fake_ai)

    metrics, issues, _ = content_gap_synthesis.build_unit_metrics_and_issues(
        db,
        class_id=class_id,
        course_name="Python for Applied AI",
        chat_turns=turns,
        enrolled_count=10,
    )

    # The hot 6-query / 3-student topic MUST be ranked #1 inside the 100-cluster AI prompt budget!
    assert len(captured_web_turns) == 100
    assert "Hot trending RAG hybrid search" in captured_web_turns[0].question
    # Nothing is dropped from unit coverage metrics: all 105 + 6 = 111 turns are counted!
    assert sum(m.web_fallbacks for m in metrics) == 111

    ticket_issue = next(i for i in issues if i.source == "ticket")
    assert ticket_issue.ticket_count == 2
    assert len(ticket_issue.ticket_items) == 2
    assert {item.student_name for item in ticket_issue.ticket_items} == {"Student 1", "Student 2"}
    assert len(ticket_issue.sample_questions) == 2


def test_pre_clustering_compresses_60_differently_worded_queries_without_overflow(
    python_class_db, monkeypatch
):
    """60 differently worded questions from 3 students across 3 topics compress into 3 AI pre-clusters (0 overflow)."""
    db = python_class_db
    class_id = db.info["class_id"]
    students = db.info["students"]
    now = datetime.now(UTC)

    turns: list[dict] = []
    # 3 students x 20 differently worded phrasings across 3 distinct topics = 60 unique questions
    for idx in range(20):
        turns.append(
            {
                "user_id": str(students[idx % 3].id),
                "answer_id": str(uuid.uuid4()),
                "question": f"How to optimize Qdrant chunking overlap variant{idx} in Unit 2?",
                "answered_at": now - timedelta(days=idx % 5),
                "is_web": True,
                "pedagogy": None,
                "document_ids": [],
            }
        )
        turns.append(
            {
                "user_id": str(students[idx % 3].id),
                "answer_id": str(uuid.uuid4()),
                "question": f"FastAPI streaming SSE timeout variation{idx} in Unit 4?",
                "answered_at": now - timedelta(days=idx % 5),
                "is_web": True,
                "pedagogy": None,
                "document_ids": [],
            }
        )
        turns.append(
            {
                "user_id": str(students[idx % 3].id),
                "answer_id": str(uuid.uuid4()),
                "question": f"Supervised learning precision recall curve case{idx} in Unit 1?",
                "answered_at": now - timedelta(days=idx % 5),
                "is_web": True,
                "pedagogy": None,
                "document_ids": [],
            }
        )

    captured_counts: list[int] = []

    def fake_ai(**kwargs):
        captured_counts.extend(kwargs.get("web_turn_counts") or [])

    monkeypatch.setattr(content_gap_synthesis, "_synthesize_issues_ai", fake_ai)

    metrics, _, _ = content_gap_synthesis.build_unit_metrics_and_issues(
        db,
        class_id=class_id,
        course_name="Python for Applied AI",
        chat_turns=turns,
        enrolled_count=30,
    )

    # All 60 differently worded questions compressed cleanly into 3 topic pre-clusters (20 each, 0 lost!)
    assert len(captured_counts) == 3
    assert sum(captured_counts) == 60
    assert sum(m.web_fallbacks for m in metrics) == 60


def test_intent_separated_pre_clustering_and_multi_angle_resolution_steps(python_class_db, monkeypatch):
    """Same topic asked across definition, code example, and debugging splits into intent pre-clusters
    for AI visibility and emits structured per-angle resolution_steps bullets."""
    db = python_class_db
    class_id = db.info["class_id"]
    students = db.info["students"]
    now = datetime.now(UTC)

    # 3 web questions about Qdrant chunking across 3 distinct intents: theory, exercises (code), debugging (error)
    turns = [
        {
            "user_id": str(students[0].id),
            "answer_id": str(uuid.uuid4()),
            "question": "What is Qdrant chunking overlap in RAG Foundation Unit 2?",
            "answered_at": now - timedelta(days=2),
            "is_web": True,
            "pedagogy": None,
            "document_ids": [],
        },
        {
            "user_id": str(students[1].id),
            "answer_id": str(uuid.uuid4()),
            "question": "Show a Python code example implementing Qdrant chunking overlap in Unit 2",
            "answered_at": now - timedelta(days=1),
            "is_web": True,
            "pedagogy": None,
            "document_ids": [],
        },
        {
            "user_id": str(students[2].id),
            "answer_id": str(uuid.uuid4()),
            "question": "Fix dimension mismatch error during Qdrant chunking upsert in Unit 2",
            "answered_at": now,
            "is_web": True,
            "pedagogy": None,
            "document_ids": [],
        },
    ]

    captured_intents: list[str] = []

    def fake_ai(**kwargs):
        captured_intents.extend(kwargs.get("web_turn_intents") or [])

    monkeypatch.setattr(content_gap_synthesis, "_synthesize_issues_ai", fake_ai)

    content_gap_synthesis.build_unit_metrics_and_issues(
        db,
        class_id=class_id,
        course_name="Python for Applied AI",
        chat_turns=turns,
        enrolled_count=10,
    )

    # All 3 distinct angles (theory, exercises, debugging) were kept visible to AI!
    assert set(captured_intents) == {"theory", "exercises", "debugging"}

    # Deterministic bullet builder produces one bullet per distinct angle when multiple intents are present
    steps = content_gap_synthesis._default_resolution_steps(
        [t["question"] for t in turns],
        "Unit 2",
        "RAG Foundation",
        "Qdrant chunking overlap",
        "telemetry",
    )
    assert len(steps) == 3
    assert any(s.startswith("Concept:") for s in steps)
    assert any(s.startswith("Code Example:") for s in steps)
    assert any(s.startswith("Debugging:") for s in steps)


def test_window_days_filtering_and_persistent_l2_db_cache(python_class_db, monkeypatch):
    """days=7 excludes older chats, and clearing L1 RAM cache still hits L2 persistent DB cache."""
    db = python_class_db
    class_id = db.info["class_id"]
    students = db.info["students"]
    now = datetime.now(UTC)

    _add_web_turn(
        db,
        class_id=class_id,
        student_id=students[0].id,
        question="Old 20-day web query about RAG embeddings in Unit 2",
        created_at=now - timedelta(days=20),
    )
    _add_web_turn(
        db,
        class_id=class_id,
        student_id=students[1].id,
        question="Recent 2-day web query about FastAPI SSE in Unit 4",
        created_at=now - timedelta(days=2),
    )
    db.commit()

    ai_calls = 0

    def counting_ai(**kwargs):
        nonlocal ai_calls
        ai_calls += 1

    monkeypatch.setattr(content_gap_synthesis, "_synthesize_issues_ai", counting_ai)

    resp_7d = content_gap_service.compute_content_gap_dashboard(db, class_id, days=7, force_refresh=True)
    assert resp_7d.window_days == 7
    assert sum(m.web_fallbacks for m in resp_7d.unit_metrics) == 1

    resp_30d = content_gap_service.compute_content_gap_dashboard(db, class_id, days=30, force_refresh=True)
    assert resp_30d.window_days == 30
    assert sum(m.web_fallbacks for m in resp_30d.unit_metrics) == 2
    calls_before_restart = ai_calls

    # Simulate server restart by wiping L1 RAM cache ONLY -> should hit L2 DB cache with 0 extra AI calls!
    content_gap_service.clear_dashboard_cache(class_id, db=None)
    resp_30d_reloaded = content_gap_service.compute_content_gap_dashboard(
        db, class_id, days=30, force_refresh=False
    )
    assert resp_30d_reloaded.window_days == 30
    assert sum(m.web_fallbacks for m in resp_30d_reloaded.unit_metrics) == 2
    assert ai_calls == calls_before_restart




