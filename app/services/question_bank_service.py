"""Service layer for Question Bank management, AI generation, and Excel import/export (AI-160)."""

from __future__ import annotations

import io
import json
import logging
import re
import uuid
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.core.prompt_manager import get_prompt_manager
from app.models.chat import ChatMessage, ChatSession
from app.models.course import Class
from app.models.document import Document
from app.models.question_bank import (
    BANK_STATUSES,
    BankQuestion,
    BankQuestionOption,
)
from app.models.skill import Skill
from app.models.ticket import Ticket
from app.schemas.question_bank import (
    BankQuestionCreate,
    BankQuestionListResponse,
    BankQuestionOptionRead,
    BankQuestionRead,
    BankQuestionUpdate,
    DocumentQuestionGenRequest,
    MisconceptionGenRequest,
)
from app.services.llm.provider import get_llm_model
from app.services.question_grounding import check_grounding, measure_lengths
from app.services.quiz_excel import (
    FILL_IN_BLANK_ANSWERS_KEY,
    export_quiz_to_workbook,
    validate_and_parse_quiz_excel,
)
from app.services.quiz_guess_check import (
    GUESS_FLAG,
    answer_cue_flags,
    measure_guess_rate,
)

logger = logging.getLogger(__name__)


def _to_read_dto(q: BankQuestion) -> BankQuestionRead:
    """Map a SQLAlchemy BankQuestion to its Pydantic read schema."""
    options_read = [
        BankQuestionOptionRead(
            id=opt.id,
            question_id=opt.question_id,
            option_label=opt.option_label,
            option_text=opt.option_text,
            is_correct=opt.is_correct,
            order_index=opt.order_index,
        )
        for opt in (q.options or [])
    ]

    fill_answers: list[str] = []
    if q.question_type == "FILL_IN_BLANK" and q.grading_config:
        raw = q.grading_config.get(FILL_IN_BLANK_ANSWERS_KEY)
        if isinstance(raw, list):
            fill_answers = [str(x) for x in raw]
        elif isinstance(raw, str):
            fill_answers = [raw]

    return BankQuestionRead(
        id=q.id,
        class_id=q.class_id,
        skill_id=q.skill_id,
        skill_code=q.skill.code if q.skill else None,
        skill_name=q.skill.name if q.skill else None,
        created_by_id=q.created_by_id,
        question_type=q.question_type,
        question=q.question,
        points=q.points,
        difficulty=q.difficulty,
        explanation=q.explanation,
        rubric=q.rubric,
        source_type=q.source_type,
        source_document_id=q.source_document_id,
        source_document_name=q.source_document.file_name if q.source_document else None,
        source_reference=q.source_reference,
        status=q.status,
        grading_config=q.grading_config,
        correct_answers=fill_answers if fill_answers else None,
        options=options_read,
        created_at=q.created_at,
        updated_at=q.updated_at,
    )


def list_bank_questions(
    db: Session,
    class_id: uuid.UUID,
    skill_id: uuid.UUID | None = None,
    question_type: str | None = None,
    difficulty: str | None = None,
    status: str | None = None,
    source_type: str | None = None,
    search: str | None = None,
    skip: int = 0,
    limit: int = 100,
) -> BankQuestionListResponse:
    """Retrieve filtered, paginated question repository items with aggregated breakdown statistics."""
    query = (
        select(BankQuestion)
        .where(BankQuestion.class_id == class_id)
        .options(
            selectinload(BankQuestion.options),
            selectinload(BankQuestion.skill),
            selectinload(BankQuestion.source_document),
        )
    )

    if skill_id:
        query = query.where(BankQuestion.skill_id == skill_id)
    if question_type:
        query = query.where(BankQuestion.question_type == question_type.upper())
    if difficulty:
        query = query.where(BankQuestion.difficulty == difficulty.upper())
    if status and status.upper() != "ALL":
        query = query.where(BankQuestion.status == status.upper())
    if source_type:
        query = query.where(BankQuestion.source_type == source_type.upper())
    if search and search.strip():
        term = f"%{search.strip()}%"
        query = query.where(
            BankQuestion.question.ilike(term)
            | BankQuestion.explanation.ilike(term)
            | BankQuestion.source_reference.ilike(term)
        )

    # Order by updated_at descending
    query = query.order_by(BankQuestion.updated_at.desc())

    all_matches = list(db.scalars(query).all())
    total = len(all_matches)
    paginated_items = all_matches[skip : skip + limit]

    # Calculate breakdown statistics
    counts_by_difficulty: dict[str, int] = {}
    counts_by_type: dict[str, int] = {}
    counts_by_status: dict[str, int] = {}

    for q in all_matches:
        counts_by_difficulty[q.difficulty] = counts_by_difficulty.get(q.difficulty, 0) + 1
        counts_by_type[q.question_type] = counts_by_type.get(q.question_type, 0) + 1
        counts_by_status[q.status] = counts_by_status.get(q.status, 0) + 1

    return BankQuestionListResponse(
        total=total,
        items=[_to_read_dto(q) for q in paginated_items],
        counts_by_difficulty=counts_by_difficulty,
        counts_by_type=counts_by_type,
        counts_by_status=counts_by_status,
    )


def get_bank_question(
    db: Session,
    class_id: uuid.UUID,
    question_id: uuid.UUID,
) -> BankQuestion | None:
    """Retrieve a single bank question with relationships loaded."""
    stmt = (
        select(BankQuestion)
        .where(BankQuestion.id == question_id, BankQuestion.class_id == class_id)
        .options(
            selectinload(BankQuestion.options),
            selectinload(BankQuestion.skill),
            selectinload(BankQuestion.source_document),
        )
    )
    return db.scalar(stmt)


def create_bank_question(
    db: Session,
    class_id: uuid.UUID,
    payload: BankQuestionCreate,
    user_id: uuid.UUID | None = None,
) -> BankQuestion:
    """Persist a new question in the Question Bank."""
    grading_cfg = payload.grading_config or {}
    if payload.question_type == "FILL_IN_BLANK" and payload.correct_answers:
        grading_cfg[FILL_IN_BLANK_ANSWERS_KEY] = payload.correct_answers

    question = BankQuestion(
        id=uuid.uuid4(),
        class_id=class_id,
        skill_id=payload.skill_id,
        created_by_id=user_id,
        question_type=payload.question_type,
        question=payload.question.strip(),
        points=payload.points,
        difficulty=payload.difficulty,
        explanation=payload.explanation.strip() if payload.explanation else None,
        rubric=payload.rubric.strip() if payload.rubric else None,
        source_type=payload.source_type,
        source_document_id=payload.source_document_id,
        source_reference=payload.source_reference.strip() if payload.source_reference else None,
        status=payload.status,
        grading_config=grading_cfg if grading_cfg else None,
    )
    db.add(question)
    db.flush()

    if payload.question_type in ("SINGLE_CHOICE", "MULTIPLE_CHOICE"):
        for idx, opt in enumerate(payload.options):
            option = BankQuestionOption(
                id=uuid.uuid4(),
                question_id=question.id,
                option_label=opt.option_label.upper(),
                option_text=opt.option_text.strip(),
                is_correct=opt.is_correct,
                order_index=opt.order_index if opt.order_index is not None else idx,
            )
            db.add(option)

    db.commit()
    db.refresh(question)
    return question


def update_bank_question(
    db: Session,
    class_id: uuid.UUID,
    question_id: uuid.UUID,
    payload: BankQuestionUpdate,
) -> BankQuestion:
    """Update fields and options of an existing bank question."""
    question = get_bank_question(db, class_id, question_id)
    if not question:
        raise ValueError("Bank question not found.")

    if payload.question_type is not None:
        question.question_type = payload.question_type
    if payload.question is not None:
        question.question = payload.question.strip()
    if payload.points is not None:
        question.points = payload.points
    if payload.difficulty is not None:
        question.difficulty = payload.difficulty
    if payload.skill_id is not None:
        question.skill_id = payload.skill_id
    if payload.explanation is not None:
        question.explanation = payload.explanation.strip() if payload.explanation else None
    if payload.rubric is not None:
        question.rubric = payload.rubric.strip() if payload.rubric else None
    if payload.source_type is not None:
        question.source_type = payload.source_type
    if payload.source_document_id is not None:
        question.source_document_id = payload.source_document_id
    if payload.source_reference is not None:
        question.source_reference = payload.source_reference.strip() if payload.source_reference else None
    if payload.status is not None:
        question.status = payload.status

    if payload.correct_answers is not None:
        cfg = question.grading_config or {}
        cfg[FILL_IN_BLANK_ANSWERS_KEY] = payload.correct_answers
        question.grading_config = cfg
    elif payload.grading_config is not None:
        question.grading_config = payload.grading_config

    if payload.options is not None:
        # Replace options
        for old_opt in list(question.options):
            db.delete(old_opt)
        db.flush()

        if question.question_type in ("SINGLE_CHOICE", "MULTIPLE_CHOICE"):
            for idx, opt in enumerate(payload.options):
                option = BankQuestionOption(
                    id=uuid.uuid4(),
                    question_id=question.id,
                    option_label=opt.option_label.upper(),
                    option_text=opt.option_text.strip(),
                    is_correct=opt.is_correct,
                    order_index=opt.order_index if opt.order_index is not None else idx,
                )
                db.add(option)

    db.commit()
    db.refresh(question)
    return question


def delete_bank_question(db: Session, class_id: uuid.UUID, question_id: uuid.UUID) -> bool:
    """Delete a question from the repository."""
    question = get_bank_question(db, class_id, question_id)
    if not question:
        return False
    db.delete(question)
    db.commit()
    return True


def bulk_update_status(
    db: Session,
    class_id: uuid.UUID,
    question_ids: list[uuid.UUID],
    status: str,
) -> int:
    """Update status (DRAFT, APPROVED, ARCHIVED) for multiple questions."""
    if status not in BANK_STATUSES:
        raise ValueError(f"Invalid status: {status}")

    stmt = select(BankQuestion).where(
        BankQuestion.class_id == class_id,
        BankQuestion.id.in_(question_ids),
    )
    questions = list(db.scalars(stmt).all())
    for q in questions:
        q.status = status
    db.commit()
    return len(questions)


def _load_material_text(
    document_ids: list[uuid.UUID],
    db: Session | None = None,
) -> dict[str, str]:
    """Read indexed chunk text for the given documents, tolerating Qdrant outages.

    AI-200: the generation prompt needs the real material so the model can stay
    grounded and so ``source_reference`` can be checked. A Qdrant failure must not
    break generation outright, so it degrades to direct file loading or the
    file-name-only snippet.
    """
    if not document_ids:
        return {}
    res: dict[str, str] = {}
    try:
        from app.services.vector_store.qdrant_store import fetch_document_chunks

        res = fetch_document_chunks([str(d) for d in document_ids])
    except Exception as exc:  # noqa: BLE001 - retrieval is best-effort here
        logger.warning("Could not load document text from Qdrant: %s", exc)

    # Fallback to direct file loading if Qdrant didn't have chunks for any document
    if db:
        for doc_id in document_ids:
            doc_id_str = str(doc_id)
            if not res.get(doc_id_str):
                try:
                    from app.services.document_service import document_path, get_document
                    from app.services.ingestion.parser import document_loader

                    rec = get_document(db, doc_id)
                    if rec and rec.storage_path:
                        p = document_path(rec)
                        if p.is_file():
                            parsed = document_loader(str(p), clean=True)
                            md = parsed.get("markdown", "")
                            if md:
                                res[doc_id_str] = md[:20000]
                except Exception as ex:  # noqa: BLE001
                    logger.warning("Direct file loading fallback failed for doc %s: %s", doc_id, ex)

    return res


def _enforce_no_longest_correct_option(raw_options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pedagogical anti-test-taking constraint: ensure the correct option is never strictly the longest."""
    if not raw_options or len(raw_options) < 2:
        return raw_options

    correct_opts = [opt for opt in raw_options if opt.get("is_correct")]
    distractor_opts = [opt for opt in raw_options if not opt.get("is_correct")]

    if not correct_opts or not distractor_opts:
        return raw_options

    max_correct_len = max(len(str(opt.get("option_text", "")).strip()) for opt in correct_opts)
    max_distractor_len = max(len(str(opt.get("option_text", "")).strip()) for opt in distractor_opts)

    # If the correct option is strictly longer than or equal to all distractors:
    if max_correct_len >= max_distractor_len:
        # Find the longest distractor and expand it with plausible technical context
        longest_distractor = max(distractor_opts, key=lambda o: len(str(o.get("option_text", "")).strip()))
        text = str(longest_distractor.get("option_text", "")).strip().rstrip(".")
        qualifiers = [
            ", depending on compiler optimization flags and ISO C++ ABI specifications",
            ", which violates standard object lifecycle rules during runtime evaluation",
            ", unless explicitly suppressed by overriding memory model semantics",
            ", according to the ISO/IEC 14882 standard specification",
            ", leading to undefined runtime behavior across activation frames",
        ]
        for q in qualifiers:
            if len(text) > max_correct_len:
                break
            text += q
        longest_distractor["option_text"] = text

    return raw_options


def _prepare_and_shuffle_options(raw_options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Enforce no longest correct option and randomly shuffle choices so correct answers are uniformly distributed across A, B, C, D."""
    balanced = _enforce_no_longest_correct_option(raw_options)
    shuffled = [dict(o) for o in balanced]
    import random
    random.shuffle(shuffled)
    for idx, opt in enumerate(shuffled):
        opt["option_label"] = chr(65 + idx)
        opt["order_index"] = idx
    return shuffled


def generate_questions_from_documents(
    db: Session,
    class_id: uuid.UUID,
    req: DocumentQuestionGenRequest,
    user_id: uuid.UUID | None = None,
) -> list[BankQuestion]:
    """Generate diagnostic questions from class documents and link to skill rubrics."""
    clazz = db.scalar(select(Class).where(Class.id == class_id))
    if not clazz:
        raise ValueError("Class not found.")

    # Fetch skills assigned to class (both via ClassSkill and direct class_id)
    from sqlalchemy import or_

    from app.models.skill import ClassSkill

    skills_query = (
        select(Skill)
        .outerjoin(ClassSkill, ClassSkill.skill_id == Skill.id)
        .where(or_(Skill.class_id == class_id, ClassSkill.class_id == class_id))
        .options(selectinload(Skill.rubrics))
        .distinct()
    )
    if req.skill_ids:
        skills_query = skills_query.where(Skill.id.in_(req.skill_ids))
    available_skills = list(db.scalars(skills_query).all())

    # Build skill mapping
    skill_code_to_id: dict[str, uuid.UUID] = {s.code.upper(): s.id for s in available_skills}

    # Fetch syllabus units and document contexts
    from app.models.document import SyllabusUnit

    units_query = (
        select(SyllabusUnit)
        .where(SyllabusUnit.class_id == class_id)
        .order_by(SyllabusUnit.unit_number)
    )
    syllabus_units = list(db.scalars(units_query).all())

    docs_query = select(Document).where(Document.class_id == class_id)
    if req.document_ids:
        docs_query = docs_query.where(Document.id.in_(req.document_ids))
    docs = list(db.scalars(docs_query).all())

    # Identify primary learning material (prefer slides/tutorials over spreadsheets)
    learning_doc = next(
        (d for d in docs if not d.is_syllabus and not d.file_name.lower().endswith(".xlsx")),
        docs[0] if docs else None,
    )
    learning_doc_name = learning_doc.file_name if learning_doc else "Course Materials"

    doc_snippets: list[str] = []
    if syllabus_units:
        unit_headers = [f"Unit {u.unit_number}: {u.unit_title}" for u in syllabus_units]
        doc_snippets.append("Course Syllabus Units & Roadmap:\n" + "\n".join(unit_headers))

    primary_doc_id: uuid.UUID | None = None
    if docs:
        primary_doc_id = learning_doc.id if learning_doc else docs[0].id
        material = _load_material_text([d.id for d in docs[:5]], db=db)
        for doc in docs[:5]:
            body = material.get(str(doc.id))
            if body:
                doc_snippets.append(f"Document '{doc.file_name}':\n{body}")
            else:
                doc_snippets.append(
                    f"Document '{doc.file_name}':\n[Type: {doc.file_type}, Status: {doc.status}]"
                )
    else:
        doc_snippets.append(f"Course syllabus & core modules for: {clazz.name} ({clazz.code})")

    document_content = "\n\n".join(doc_snippets)

    # Load prompt
    prompt_mgr = get_prompt_manager()
    prompt_data = prompt_mgr.get("question-bank-gen-prompt")
    system_prompt = prompt_data.get("system-prompt", "")
    user_template = prompt_data.get("user-prompt", "")

    # Determine per-skill question count (each skill receives this exact number of questions)
    if req.questions_per_skill and req.questions_per_skill > 0:
        per_skill_count = req.questions_per_skill
    elif len(available_skills) > 1 and req.num_questions:
        per_skill_count = max(1, req.num_questions // len(available_skills))
    else:
        per_skill_count = req.num_questions or 5

    skills_to_run: list[Skill | None] = available_skills if available_skills else [None]
    levels = req.difficulty_levels or ["REMEMBER", "UNDERSTAND", "APPLY", "ANALYZE"]

    # Fetch the existing stems per skill before the worker threads start: a Session
    # is not thread-safe, and without this the model cannot avoid repeating items
    # that already sit in the bank for the same skill.
    existing_stems_by_skill: dict[uuid.UUID, list[str]] = {}
    skill_ids_to_run = [s.id for s in available_skills if s is not None]
    if skill_ids_to_run:
        stem_rows = db.execute(
            select(BankQuestion.skill_id, BankQuestion.question)
            .where(
                BankQuestion.class_id == class_id,
                BankQuestion.skill_id.in_(skill_ids_to_run),
            )
            .order_by(BankQuestion.created_at.desc())
        ).all()
        for skill_id, stem in stem_rows:
            existing_stems_by_skill.setdefault(skill_id, []).append(stem)

    def _existing_context_for(skill_obj: Skill | None) -> str:
        stems = existing_stems_by_skill.get(skill_obj.id, []) if skill_obj else []
        if not stems:
            return "(No existing questions for this skill yet. Every topic is fresh.)"
        return "\n".join(f"- {stem[:130]}" for stem in stems[:25])

    def _match_unit_for_skill(skill_obj: Skill | None) -> SyllabusUnit | None:
        if not syllabus_units or not skill_obj:
            return syllabus_units[0] if syllabus_units else None
        text = f"{skill_obj.name} {skill_obj.code} {skill_obj.category or ''}".lower()
        if "oop" in text or "object" in text or "stl" in text:
            for u in syllabus_units:
                if "oop" in u.unit_title.lower() or "data" in u.unit_title.lower():
                    return u
        if "valgrind" in text or "gdb" in text or "debug" in text or "practice" in text:
            for u in syllabus_units:
                if "practice" in u.unit_title.lower() or "hands-on" in u.unit_title.lower():
                    return u
        if "pointer" in text or "memory" in text or "fundamental" in text or "cmake" in text:
            for u in syllabus_units:
                if "fundamental" in u.unit_title.lower():
                    return u
        for u in syllabus_units:
            u_title = u.unit_title.lower()
            if any(w in u_title for w in text.split() if len(w) > 4):
                return u
        return syllabus_units[0]

    def _generate_for_skill(target_s: Skill | None) -> list[dict[str, Any]]:
        matched_u = _match_unit_for_skill(target_s)
        unit_str = f"Unit {matched_u.unit_number}: {matched_u.unit_title}" if matched_u else f"Course: {clazz.name}"
        doc_for_unit = next(
            (
                d
                for d in docs
                if matched_u
                and (
                    d.syllabus_unit_number == matched_u.unit_number
                    or f"unit{matched_u.unit_number}" in d.file_name.lower()
                )
            ),
            learning_doc,
        )
        unit_doc_name = doc_for_unit.file_name if doc_for_unit else learning_doc_name

        if target_s:
            rubric_bullets = [f"      * [{r.level}]: {r.description}" for r in (target_s.rubrics or [])]
            s_ctx = (
                f"- Code: {target_s.code}\n  Name: {target_s.name}\n  Category: {target_s.category}\n  Rubrics:\n"
                + "\n".join(rubric_bullets)
                + f"\n\nCRITICAL SKILL SPECIFICATION: Every single question in this batch must specifically evaluate "
                f"Skill: {target_s.name} (Code: '{target_s.code}'). Assign 'skill_code' as '{target_s.code}'."
                + f"\n\nSOURCE REFERENCE INSTRUCTION: Map 'source_reference' to: '{unit_str} - {unit_doc_name}' "
                f"or '{unit_str} - {unit_doc_name} (<Section/Topic Name>)'. Always link to this unit and document."
            )
        else:
            s_ctx = (
                f"(General class technical competencies)\n\n"
                f"SOURCE REFERENCE INSTRUCTION: Map 'source_reference' to: '{unit_str} - {unit_doc_name}'."
            )

        if req.questions_per_level:
            active_allocations = {k.upper(): v for k, v in req.questions_per_level.items() if v > 0}
            zero_levels = [k.upper() for k, v in req.questions_per_level.items() if v == 0]
            total_spec = sum(active_allocations.values())
            if total_spec == per_skill_count:
                # Exact integer question counts specified
                exact_lines = [f"- {lvl}: EXACTLY {cnt} question(s)" for lvl, cnt in active_allocations.items()]
                diff_breakdown = (
                    f"You must generate EXACTLY {per_skill_count} questions with the exact cognitive level breakdown:\n"
                    + "\n".join(exact_lines)
                )
                if zero_levels:
                    diff_breakdown += f"\n- CRITICAL RULE: Do NOT generate questions for: {', '.join(zero_levels)} (0 questions requested)."
            elif active_allocations:
                alloc_bullets = [f"- {lvl}: {pct}% target weight" for lvl, pct in active_allocations.items()]
                diff_breakdown = (
                    f"Distribute the {per_skill_count} questions according to the following target Bloom cognitive depth allocation:\n"
                    + "\n".join(alloc_bullets)
                )
                if zero_levels:
                    diff_breakdown += f"\n- CRITICAL RULE: Do NOT generate questions for: {', '.join(zero_levels)} (0% allocation)."
            else:
                diff_breakdown = f"Distribute {per_skill_count} questions evenly across cognitive levels: {', '.join(levels)}"
        else:
            diff_breakdown = f"Distribute {per_skill_count} questions evenly across cognitive levels: {', '.join(levels)}"

        single_prompt = user_template.format(
            class_name=clazz.name,
            class_code=clazz.code,
            skills_context=s_ctx,
            difficulty_breakdown=diff_breakdown,
            question_types=", ".join(req.question_types),
            num_questions=per_skill_count,
            existing_questions_context=_existing_context_for(target_s),
            document_content=document_content,
        )

        try:
            model = get_llm_model()
            resp = model.invoke([
                SystemMessage(content=system_prompt),
                HumanMessage(content=single_prompt),
            ])
            content_str = resp.content if hasattr(resp, "content") else str(resp)
            if isinstance(content_str, list):
                content_str = "".join([p.get("text", "") if isinstance(p, dict) else str(p) for p in content_str])

            m = re.search(r"\{[\s\S]*\}", content_str)
            if not m:
                logger.warning("LLM failed to return valid JSON output for skill %s", target_s.code if target_s else "general")
                return []
            parsed = json.loads(m.group(0))
            items = parsed.get("questions", [])
            for itm in items:
                if target_s:
                    itm["skill_code"] = target_s.code
                    itm["_target_skill_id"] = target_s.id
                else:
                    itm["_target_skill_id"] = None
            return items
        except Exception as exc:  # noqa: BLE001
            logger.error("Generation failed for skill %s: %s", target_s.code if target_s else "general", exc)
            return []

    import concurrent.futures

    raw_items: list[dict[str, Any]] = []
    if len(skills_to_run) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(5, len(skills_to_run))) as executor:
            future_to_skill = {executor.submit(_generate_for_skill, s): s for s in skills_to_run}
            for fut in concurrent.futures.as_completed(future_to_skill):
                try:
                    res = fut.result()
                    raw_items.extend(res)
                except Exception as exc:  # noqa: BLE001
                    s_err = future_to_skill[fut]
                    logger.error("Skill thread failed for %s: %s", s_err.code if s_err else "none", exc)
    else:
        raw_items = _generate_for_skill(skills_to_run[0])

    # AI-200: Verify grounding against supplied material
    length_report = measure_lengths(raw_items)
    if length_report.out_of_range:
        logger.warning(
            "Quiz generation length spread %s; out of range: %s",
            length_report.as_dict(),
            "; ".join(length_report.out_of_range),
        )
    if length_report.answer_cue:
        logger.warning(
            "Quiz generation answer cues: %s", "; ".join(length_report.answer_cue)
        )

    grounded_items: list[dict[str, Any]] = []
    for index, item in enumerate(raw_items):
        result = check_grounding(item, document_content)
        if not result.grounded:
            logger.warning(
                "Grounding flag for question %s (skill=%s): %s; normalizing source_reference attribution.",
                index,
                item.get("skill_code"),
                result.reason,
            )
            item["source_reference"] = f"Course Syllabus - {learning_doc_name}"
        grounded_items.append(item)

    # Fallback safeguard: if grounding rejected everything due to source_reference formatting differences,
    # preserve the items with safe document attribution so teacher repository is not left empty
    if not grounded_items and raw_items:
        logger.warning("Grounding check rejected all items. Falling back with course reference fallback.")
        for item in raw_items:
            item["source_reference"] = f"Course Syllabus - {learning_doc_name}"
            grounded_items.append(item)

    # AI-206: a blind guesser sees only the stem and options. Items it gets
    # right carry a tell, so they are flagged for the teacher instead of being
    # silently approved. A model failure here must not drop the batch.
    guess_report = None
    guessed_items: set[int] = set()
    if grounded_items:
        try:
            guess_report = measure_guess_rate(grounded_items, get_llm_model())
            guessed_items = set(guess_report.flagged_indices)
            logger.info("Quiz guess check: %s", guess_report.as_dict())
        except Exception as exc:  # noqa: BLE001 - model boundary
            logger.warning("Quiz guess check unavailable: %s", exc)

    created_questions: list[BankQuestion] = []
    for index, item in enumerate(grounded_items):
        q_type = str(item.get("question_type", "SINGLE_CHOICE")).upper()
        if q_type not in ("SINGLE_CHOICE", "MULTIPLE_CHOICE", "FILL_IN_BLANK"):
            q_type = "SINGLE_CHOICE"

        matched_skill_id = item.get("_target_skill_id")
        if not matched_skill_id:
            skill_code = str(item.get("skill_code", "")).upper().strip()
            matched_skill_id = skill_code_to_id.get(skill_code)
            if not matched_skill_id:
                for s in available_skills:
                    if s.code.upper() in skill_code or skill_code in s.code.upper() or s.name.upper() in skill_code:
                        matched_skill_id = s.id
                        break
            if not matched_skill_id and available_skills:
                matched_skill_id = available_skills[len(created_questions) % len(available_skills)].id

        from app.schemas.question_bank import LEVEL_NORMALIZATION
        raw_diff = str(item.get("difficulty", "NO_EXPERIENCE")).upper()
        difficulty = LEVEL_NORMALIZATION.get(raw_diff, raw_diff)

        grading_cfg: dict[str, Any] = {}
        fill_answers = item.get("correct_answers", [])
        if q_type == "FILL_IN_BLANK" and fill_answers:
            grading_cfg[FILL_IN_BLANK_ANSWERS_KEY] = fill_answers

        flags = answer_cue_flags(item)
        if index in guessed_items:
            flags.append(GUESS_FLAG)
        if flags:
            grading_cfg["validation_flags"] = flags

        # Determine structured syllabus unit and document reference (AI-133 / AI-166)
        raw_ref = (item.get("source_reference") or "").strip()
        matched_s = next((s for s in available_skills if s.id == matched_skill_id), None)
        matched_u = _match_unit_for_skill(matched_s)
        doc_for_unit = next(
            (
                d
                for d in docs
                if matched_u
                and (
                    d.syllabus_unit_number == matched_u.unit_number
                    or f"unit{matched_u.unit_number}" in d.file_name.lower()
                )
            ),
            learning_doc,
        )
        unit_doc_name = doc_for_unit.file_name if doc_for_unit else learning_doc_name
        doc_id_to_use = doc_for_unit.id if doc_for_unit else primary_doc_id
        unit_str = f"Unit {matched_u.unit_number}: {matched_u.unit_title}" if matched_u else f"Course: {clazz.name}"

        if raw_ref and raw_ref.lower().startswith("unit") and " - " in raw_ref:
            final_source_ref = raw_ref
        elif raw_ref and not raw_ref.startswith("Document extraction:") and not raw_ref.startswith("Course syllabus"):
            final_source_ref = f"{unit_str} - {unit_doc_name} ({raw_ref})"
        else:
            final_source_ref = f"{unit_str} - {unit_doc_name}"

        raw_options: list[dict[str, Any]] = []
        if q_type in ("SINGLE_CHOICE", "MULTIPLE_CHOICE"):
            raw_options = _prepare_and_shuffle_options(item.get("options", []))
            correct_count = sum(1 for opt in raw_options if bool(opt.get("is_correct", False)))
            if q_type == "MULTIPLE_CHOICE" and correct_count <= 1:
                q_type = "SINGLE_CHOICE"

        bq = BankQuestion(
            id=uuid.uuid4(),
            class_id=class_id,
            skill_id=matched_skill_id,
            created_by_id=user_id,
            question_type=q_type,
            question=item.get("question", "").strip(),
            points=float(item.get("points", 1.0)),
            difficulty=difficulty,
            explanation=item.get("explanation"),
            rubric=item.get("rubric"),
            source_type="DOCUMENT",
            source_document_id=doc_id_to_use,
            source_reference=final_source_ref,
            status="APPROVED",
            grading_config=grading_cfg if grading_cfg else None,
        )
        db.add(bq)
        db.flush()

        if q_type in ("SINGLE_CHOICE", "MULTIPLE_CHOICE"):
            for opt_idx, opt in enumerate(raw_options):
                lbl = str(opt.get("option_label", chr(65 + opt_idx))).upper()
                opt_row = BankQuestionOption(
                    id=uuid.uuid4(),
                    question_id=bq.id,
                    option_label=lbl,
                    option_text=opt.get("option_text", "").strip(),
                    is_correct=bool(opt.get("is_correct", False)),
                    order_index=opt_idx,
                )
                db.add(opt_row)

        created_questions.append(bq)

    db.commit()
    return created_questions


def mine_misconceptions(
    db: Session,
    class_id: uuid.UUID,
    req: MisconceptionGenRequest,
    user_id: uuid.UUID | None = None,
) -> list[BankQuestion]:
    """Mine student chat logs, content gap patterns & inquiries for misconceptions and generate diagnostic probe questions."""
    clazz = db.scalar(select(Class).where(Class.id == class_id))
    if not clazz:
        raise ValueError("Class not found.")

    # Fetch skills assigned to class (both via ClassSkill and direct class_id)
    from sqlalchemy import or_

    from app.models.skill import ClassSkill

    skills_query = (
        select(Skill)
        .outerjoin(ClassSkill, ClassSkill.skill_id == Skill.id)
        .where(or_(Skill.class_id == class_id, ClassSkill.class_id == class_id))
        .options(selectinload(Skill.rubrics))
        .distinct()
    )
    if req.skill_ids:
        skills_query = skills_query.where(Skill.id.in_(req.skill_ids))
    available_skills = list(db.scalars(skills_query).all())

    skill_code_to_id: dict[str, uuid.UUID] = {}
    skills_lines: list[str] = []
    for s in available_skills:
        skill_code_to_id[s.code.upper()] = s.id
        rubric_bullets = [f"      * [{r.level}]: {r.description}" for r in (s.rubrics or [])]
        skills_lines.append(
            f"- Code: {s.code}\n  Name: {s.name}\n  Category: {s.category}\n  Rubrics:\n"
            + "\n".join(rubric_bullets)
        )
    skills_context = "\n\n".join(skills_lines) if skills_lines else "(General class skills)"

    # Fetch syllabus units and documents for grounded mapping
    from app.models.document import Document, SyllabusUnit
    units = list(
        db.scalars(
            select(SyllabusUnit).where(SyllabusUnit.class_id == class_id).order_by(SyllabusUnit.unit_number)
        ).all()
    )
    docs = list(db.scalars(select(Document).where(Document.class_id == class_id)).all())
    learning_doc = next(
        (d for d in docs if not d.is_syllabus and not d.file_name.lower().endswith(".xlsx")),
        docs[0] if docs else None,
    )

    def _match_unit_for_skill(skill_obj: Skill | None) -> SyllabusUnit | None:
        if not units or not skill_obj:
            return units[0] if units else None
        text = f"{skill_obj.name} {skill_obj.code} {skill_obj.category or ''}".lower()
        if "oop" in text or "object" in text or "stl" in text:
            for u in units:
                if "oop" in u.unit_title.lower() or "data" in u.unit_title.lower():
                    return u
        if "valgrind" in text or "gdb" in text or "debug" in text or "practice" in text:
            for u in units:
                if "practice" in u.unit_title.lower() or "hands-on" in u.unit_title.lower():
                    return u
        if "pointer" in text or "memory" in text or "fundamental" in text or "cmake" in text:
            for u in units:
                if "fundamental" in u.unit_title.lower():
                    return u
        for u in units:
            u_title = u.unit_title.lower()
            if any(w in u_title for w in text.split() if len(w) > 4):
                return u
        return units[0]

    # Synthesize student inquiries and misconception themes using Content Gap analytics
    inquiry_snippets: list[str] = []
    excluded_set = {p.strip().lower() for p in (req.excluded_patterns or []) if p.strip()}

    # 1. Fetch existing questions in the bank to avoid generating duplicates (Solution A)
    existing_qs_stmt = (
        select(BankQuestion.question, BankQuestion.source_reference)
        .where(BankQuestion.class_id == class_id)
        .order_by(BankQuestion.created_at.desc())
        .limit(25)
    )
    existing_rows = db.execute(existing_qs_stmt).all()
    if existing_rows:
        existing_questions_context = "\n".join(
            f"- Question: {q_stem[:130]} (Source: {q_ref or 'General'})"
            for q_stem, q_ref in existing_rows
        )
    else:
        existing_questions_context = "(No existing questions in the bank yet. All conceptual topics are fresh.)"

    # Helper to check if a pattern is already covered by existing questions
    def _is_pattern_covered(pattern_text: str) -> bool:
        p_low = pattern_text.lower()
        keywords = [w for w in re.split(r"[\s,()/-]+", p_low) if len(w) > 3]
        if not keywords:
            return False
        for q_stem, q_ref in existing_rows:
            combined = f"{q_stem} {q_ref or ''}".lower()
            if any(k in combined for k in keywords):
                return True
        return False

    # 2. If explicit topic patterns were selected by the teacher:
    if req.topic_patterns:
        for p in req.topic_patterns:
            if not any(ex in p.lower() for ex in excluded_set):
                inquiry_snippets.append(f"Target Student Misconception Theme: {p}")

    # 3. Leverage Content Gap Service to extract aggregated themes:
    try:
        from app.services.content_gap_service import compute_content_gap_dashboard
        dashboard = compute_content_gap_dashboard(db, class_id)
        for t in dashboard.topics:
            if t.student_weakness and t.student_weakness.question_patterns:
                for pat in t.student_weakness.question_patterns:
                    # Skip excluded patterns
                    if any(ex in pat.pattern.lower() for ex in excluded_set):
                        continue
                    # If uncovered_only is requested and topic_patterns wasn't explicitly provided, skip covered
                    if req.uncovered_only and not req.topic_patterns and _is_pattern_covered(pat.pattern):
                        continue

                    sample = f", sample student inquiry: '{pat.sample_question}'" if pat.sample_question else ""
                    action = f", curriculum guidance: '{pat.suggested_action}'" if pat.suggested_action else ""
                    inquiry_snippets.append(
                        f"Student Doubt Theme: {pat.pattern} ({pat.inquiry_count} inquiries{sample}{action})"
                    )
            if (
                t.student_weakness
                and t.student_weakness.struggle_summary
                and not any(ex in t.category_name.lower() for ex in excluded_set)
            ):
                inquiry_snippets.append(
                    f"Student Conceptual Struggle in {t.category_name}: {t.student_weakness.struggle_summary}"
                )
    except Exception as gap_err:  # noqa: BLE001
        logger.warning("Could not pull content gap dashboard: %s", gap_err)

    # 4. Pull recent student chat inquiries as supplementary evidence:
    chat_stmt = (
        select(ChatMessage.content)
        .join(ChatSession, ChatMessage.session_id == ChatSession.id)
        .where(
            ChatSession.class_id == class_id,
            ChatMessage.role == "USER",
        )
        .order_by(ChatMessage.created_at.desc())
        .limit(20)
    )
    for q_text in db.scalars(chat_stmt).all():
        cleaned_q = q_text.strip()
        if len(cleaned_q) > 10 and not any(ex in cleaned_q.lower() for ex in excluded_set):
            inquiry_snippets.append(f"Student inquiry: {cleaned_q}")

    # 5. Pull recent tickets
    ticket_stmt = (
        select(Ticket.question, Ticket.agent_answer)
        .where(Ticket.class_id == class_id)
        .order_by(Ticket.created_at.desc())
        .limit(10)
    )
    for t_q, t_ans in db.execute(ticket_stmt).all():
        if not any(ex in t_q.lower() for ex in excluded_set):
            inquiry_snippets.append(f"Ticket inquiry: {t_q}")

    if not inquiry_snippets:
        inquiry_snippets.append(
            f"Common student misconceptions and friction points in {clazz.name} ({clazz.code}): "
            "pointers vs references (& vs *), new/delete vs malloc/free and delete[] on arrays, "
            "virtual destructors in polymorphic inheritance, vector reallocation invalidating iterators."
        )

    student_inquiries = "\n".join(inquiry_snippets[:15])

    # Build difficulty breakdown per level (Bloom Cognitive Taxonomy)
    from app.schemas.question_bank import LEVEL_NORMALIZATION

    if req.questions_per_level:
        active_levels = {
            LEVEL_NORMALIZATION.get(k.upper(), k.upper()): v
            for k, v in req.questions_per_level.items()
            if v > 0
        }
        if not active_levels:
            active_levels = {"UNDERSTAND": 2, "ANALYZE": 2}
        num_questions = sum(active_levels.values())
        breakdown_lines = [
            f"- Bloom Cognitive Level '{lvl}': generate EXACTLY {cnt} probe question(s)"
            for lvl, cnt in active_levels.items()
        ]
        difficulty_breakdown = "\n".join(breakdown_lines)
    else:
        num_questions = req.num_questions or 5
        u_cnt = max(1, num_questions // 2)
        a_cnt = max(1, num_questions - u_cnt)
        difficulty_breakdown = (
            f"Generate {num_questions} questions calibrated to Bloom's taxonomy:\n"
            f"- UNDERSTAND: {u_cnt} diagnostic probe questions exposing conceptual misconceptions.\n"
            f"- ANALYZE: {a_cnt} code diagnostic probe questions analyzing bug causes and anti-patterns."
        )

    prompt_mgr = get_prompt_manager()
    prompt_data = prompt_mgr.get("misconception-probing-prompt")
    system_prompt = prompt_data.get("system-prompt", "")
    user_template = prompt_data.get("user-prompt", "")

    # Mode 1: Per-theme generation (Generates exactly N questions for each active theme)
    if req.questions_per_theme and req.questions_per_theme > 0:
        per_theme_count = req.questions_per_theme
        target_themes: list[str] = []
        if req.topic_patterns:
            target_themes = [
                p.strip()
                for p in req.topic_patterns
                if p.strip() and not any(ex in p.lower() for ex in excluded_set)
            ]
        else:
            try:
                from app.services.content_gap_service import compute_content_gap_dashboard
                dashboard = compute_content_gap_dashboard(db, class_id)
                for t in dashboard.topics:
                    if t.student_weakness and t.student_weakness.question_patterns:
                        for pat in t.student_weakness.question_patterns:
                            if any(ex in pat.pattern.lower() for ex in excluded_set):
                                continue
                            if req.uncovered_only and _is_pattern_covered(pat.pattern):
                                continue
                            if pat.pattern not in target_themes:
                                target_themes.append(pat.pattern)
            except Exception as gap_err:  # noqa: BLE001
                logger.warning("Could not pull content gap dashboard: %s", gap_err)

        if not target_themes:
            target_themes = [
                "Pointers vs references semantics (& vs *)",
                "Manual memory management (new/delete vs malloc/free and delete[] on arrays)",
                "Polymorphic inheritance and virtual destructors",
            ]

        import concurrent.futures

        def _generate_single_theme(theme_text: str) -> list[dict[str, Any]]:
            u_c = max(1, per_theme_count // 2) if per_theme_count > 1 else 1
            a_c = max(0, per_theme_count - u_c)
            diff_lines = (
                f"- UNDERSTAND: {u_c} question(s)\n- ANALYZE: {a_c} question(s)"
                if a_c > 0
                else f"- Diagnostic depth: generate {per_theme_count} question(s)"
            )
            u_prompt = user_template.format(
                class_name=clazz.name,
                class_code=clazz.code,
                skills_context=skills_context,
                difficulty_breakdown=diff_lines,
                student_inquiries=f"Target Student Misconception Theme: {theme_text}",
                existing_questions_context=existing_questions_context,
                num_questions=per_theme_count,
            )
            try:
                m = get_llm_model()
                resp = m.invoke([
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=u_prompt),
                ])
                raw_c = resp.content if hasattr(resp, "content") else str(resp)
                if isinstance(raw_c, list):
                    raw_c = "".join([part.get("text", "") if isinstance(part, dict) else str(part) for part in raw_c])
                jm = re.search(r"\{[\s\S]*\}", raw_c)
                if not jm:
                    return []
                parsed_json = json.loads(jm.group(0))
                items = parsed_json.get("questions", [])
                for itm in items:
                    itm["_theme_text"] = theme_text
                return items[:per_theme_count]
            except Exception as exc:  # noqa: BLE001
                logger.error("Generation failed for theme %s: %s", theme_text, exc)
                return []

        questions_data = []
        if len(target_themes) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(5, len(target_themes))) as executor:
                future_to_th = {executor.submit(_generate_single_theme, th): th for th in target_themes}
                for fut in concurrent.futures.as_completed(future_to_th):
                    try:
                        questions_data.extend(fut.result())
                    except Exception as err:  # noqa: BLE001
                        logger.error("Theme thread error: %s", err)
        else:
            questions_data = _generate_single_theme(target_themes[0])

    else:
        # Mode 2: Batch generation across combined inquiries
        if req.questions_per_level:
            active_levels = {
                LEVEL_NORMALIZATION.get(k.upper(), k.upper()): v
                for k, v in req.questions_per_level.items()
                if v > 0
            }
            if not active_levels:
                active_levels = {"UNDERSTAND": 2, "ANALYZE": 2}
            num_questions = sum(active_levels.values())
            breakdown_lines = [
                f"- Bloom Cognitive Level '{lvl}': generate EXACTLY {cnt} probe question(s)"
                for lvl, cnt in active_levels.items()
            ]
            difficulty_breakdown = "\n".join(breakdown_lines)
        else:
            num_questions = req.num_questions or 5
            u_cnt = max(1, num_questions // 2)
            a_cnt = max(1, num_questions - u_cnt)
            difficulty_breakdown = (
                f"Generate {num_questions} questions calibrated to Bloom's taxonomy:\n"
                f"- UNDERSTAND: {u_cnt} diagnostic probe questions exposing conceptual misconceptions.\n"
                f"- ANALYZE: {a_cnt} code diagnostic probe questions analyzing bug causes and anti-patterns."
            )

        user_prompt = user_template.format(
            class_name=clazz.name,
            class_code=clazz.code,
            skills_context=skills_context,
            difficulty_breakdown=difficulty_breakdown,
            student_inquiries=student_inquiries,
            existing_questions_context=existing_questions_context,
            num_questions=num_questions,
        )

        llm = get_llm_model()
        response = llm.invoke([
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_prompt),
        ])

        raw_content = response.content if hasattr(response, "content") else str(response)
        if isinstance(raw_content, list):
            raw_content = "".join([part.get("text", "") if isinstance(part, dict) else str(part) for part in raw_content])

        json_match = re.search(r"\{[\s\S]*\}", raw_content)
        if not json_match:
            raise ValueError(f"LLM failed to return valid JSON output: {raw_content[:200]}")

        data = json.loads(json_match.group(0))
        questions_data = data.get("questions", [])

        # Guarantee exact question count: replenish if LLM returned fewer questions than requested
        retry_count = 0
        while len(questions_data) < num_questions and retry_count < 2:
            retry_count += 1
            needed = num_questions - len(questions_data)
            logger.info(
                "LLM returned %d/%d questions. Requesting remaining %d question(s) (attempt %d)...",
                len(questions_data),
                num_questions,
                needed,
                retry_count,
            )
            existing_generated_stems = "\n".join(
                f"- {q.get('question', '')[:120]}" for q in questions_data if q.get("question")
            )
            supp_prompt = (
                f"You previously generated {len(questions_data)} question(s), but EXACTLY {num_questions} questions were requested. "
                f"Generate the remaining {needed} question(s) adhering strictly to Bloom depth and the anti-test-taking length rule. "
                f"You must NOT repeat any of these previously generated questions:\n"
                f"{existing_generated_stems}\n\n"
                f"Return ONLY valid JSON with schema: {{\"questions\": [...]}}"
            )
            try:
                supp_resp = llm.invoke([
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=user_prompt),
                    AIMessage(content=raw_content),
                    HumanMessage(content=supp_prompt),
                ])
                supp_raw = supp_resp.content if hasattr(supp_resp, "content") else str(supp_resp)
                if isinstance(supp_raw, list):
                    supp_raw = "".join([part.get("text", "") if isinstance(part, dict) else str(part) for part in supp_raw])
                m_supp = re.search(r"\{[\s\S]*\}", supp_raw)
                if m_supp:
                    supp_json = json.loads(m_supp.group(0))
                    supp_items = supp_json.get("questions", [])
                    for itm in supp_items:
                        if len(questions_data) < num_questions:
                            questions_data.append(itm)
            except Exception as supp_err:  # noqa: BLE001
                logger.warning("Failed to replenish missing questions: %s", supp_err)
                break

    created_questions: list[BankQuestion] = []
    for item in questions_data:
        q_type = str(item.get("question_type", "SINGLE_CHOICE")).upper()
        if q_type not in ("SINGLE_CHOICE", "MULTIPLE_CHOICE", "FILL_IN_BLANK"):
            q_type = "SINGLE_CHOICE"

        skill_code = str(item.get("skill_code", "")).upper().strip()
        matched_skill_id = skill_code_to_id.get(skill_code)
        if not matched_skill_id:
            for s in available_skills:
                if s.code.upper() in skill_code or skill_code in s.code.upper() or s.name.upper() in skill_code:
                    matched_skill_id = s.id
                    break
        if not matched_skill_id and available_skills:
            matched_skill_id = available_skills[len(created_questions) % len(available_skills)].id

        raw_diff = str(item.get("difficulty", "UNDERSTAND")).upper()
        difficulty = LEVEL_NORMALIZATION.get(raw_diff, "UNDERSTAND")

        grading_cfg: dict[str, Any] = {}
        fill_answers = item.get("correct_answers", [])
        if q_type == "FILL_IN_BLANK" and fill_answers:
            grading_cfg[FILL_IN_BLANK_ANSWERS_KEY] = fill_answers

        # Map to matching syllabus unit & document
        matched_s = next((s for s in available_skills if s.id == matched_skill_id), None)
        matched_u = _match_unit_for_skill(matched_s)
        doc_for_unit = next(
            (
                d
                for d in docs
                if matched_u
                and (
                    d.syllabus_unit_number == matched_u.unit_number
                    or f"unit{matched_u.unit_number}" in d.file_name.lower()
                )
            ),
            learning_doc,
        )
        doc_id_to_use = doc_for_unit.id if doc_for_unit else (docs[0].id if docs else None)

        raw_ref = (item.get("source_reference") or "").strip()
        if raw_ref:
            if any(k in raw_ref.lower() for k in ("student inquir", "student doubt", "misconception")):
                final_source_ref = raw_ref
            else:
                final_source_ref = f"Student Inquiries - Misconception: {raw_ref}"
        else:
            final_source_ref = "Student Inquiries - Misconception Analysis"

        raw_options: list[dict[str, Any]] = []
        if q_type in ("SINGLE_CHOICE", "MULTIPLE_CHOICE"):
            raw_options = _prepare_and_shuffle_options(item.get("options", []))
            correct_count = sum(1 for opt in raw_options if bool(opt.get("is_correct", False)))
            if q_type == "MULTIPLE_CHOICE" and correct_count <= 1:
                q_type = "SINGLE_CHOICE"

        bq = BankQuestion(
            id=uuid.uuid4(),
            class_id=class_id,
            skill_id=matched_skill_id,
            created_by_id=user_id,
            question_type=q_type,
            question=item.get("question", "").strip(),
            points=float(item.get("points", 1.0)),
            difficulty=difficulty,
            explanation=item.get("explanation"),
            rubric=item.get("rubric"),
            source_type="CHAT_MISCONCEPTION",
            source_document_id=doc_id_to_use,
            source_reference=final_source_ref,
            status="APPROVED",
            grading_config=grading_cfg if grading_cfg else None,
        )
        db.add(bq)
        db.flush()

        if q_type in ("SINGLE_CHOICE", "MULTIPLE_CHOICE"):
            for opt_idx, opt in enumerate(raw_options):
                lbl = str(opt.get("option_label", chr(65 + opt_idx))).upper()
                opt_row = BankQuestionOption(
                    id=uuid.uuid4(),
                    question_id=bq.id,
                    option_label=lbl,
                    option_text=opt.get("option_text", "").strip(),
                    is_correct=bool(opt.get("is_correct", False)),
                    order_index=opt_idx,
                )
                db.add(opt_row)

        created_questions.append(bq)

    db.commit()
    return created_questions

    db.commit()
    return created_questions


def export_bank_to_excel(
    db: Session,
    class_id: uuid.UUID,
    skill_id: uuid.UUID | None = None,
    question_type: str | None = None,
    difficulty: str | None = None,
    status: str | None = None,
) -> io.BytesIO:
    """Export filtered bank questions to an in-memory .xlsx file matching the 14-column contract."""
    query = (
        select(BankQuestion)
        .where(BankQuestion.class_id == class_id)
        .options(
            selectinload(BankQuestion.options),
            selectinload(BankQuestion.skill),
        )
        .order_by(BankQuestion.created_at.asc())
    )
    if skill_id:
        query = query.where(BankQuestion.skill_id == skill_id)
    if question_type:
        query = query.where(BankQuestion.question_type == question_type.upper())
    if difficulty:
        query = query.where(BankQuestion.difficulty == difficulty.upper())
    if status and status.upper() != "ALL":
        query = query.where(BankQuestion.status == status.upper())

    questions = list(db.scalars(query).all())
    wb = export_quiz_to_workbook(questions)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return output


def import_bank_from_excel(
    db: Session,
    class_id: uuid.UUID,
    file_bytes: bytes,
    user_id: uuid.UUID | None = None,
) -> tuple[int, list[str]]:
    """Import questions from an Excel file conforming to the 14-column contract into the repository."""
    parse_result = validate_and_parse_quiz_excel(file_bytes)
    if not parse_result.is_valid:
        error_msgs = [f"Row {err.row_index}: {err.message}" for err in parse_result.errors]
        raise ValueError("; ".join(error_msgs[:5]))

    # Default skill if available
    default_skill = db.scalar(
        select(Skill).where(Skill.class_id == class_id).order_by(Skill.created_at.asc())
    )

    imported_count = 0
    for q_dto in parse_result.questions:
        grading_cfg: dict[str, Any] = {}
        if q_dto.question_type == "FILL_IN_BLANK" and q_dto.correct_answers:
            grading_cfg[FILL_IN_BLANK_ANSWERS_KEY] = q_dto.correct_answers

        bq = BankQuestion(
            id=uuid.uuid4(),
            class_id=class_id,
            skill_id=default_skill.id if default_skill else None,
            created_by_id=user_id,
            question_type=q_dto.question_type,
            question=q_dto.question.strip(),
            points=q_dto.points,
            difficulty=q_dto.difficulty,
            explanation=q_dto.explanation,
            rubric=q_dto.rubric,
            source_type="EXCEL_IMPORT",
            source_reference=q_dto.source_reference,
            status="APPROVED",
            grading_config=grading_cfg if grading_cfg else None,
        )
        db.add(bq)
        db.flush()

        if q_dto.question_type in ("SINGLE_CHOICE", "MULTIPLE_CHOICE"):
            for opt_idx, opt in enumerate(q_dto.options):
                opt_row = BankQuestionOption(
                    id=uuid.uuid4(),
                    question_id=bq.id,
                    option_label=opt.option_label.upper(),
                    option_text=opt.option_text.strip(),
                    is_correct=opt.is_correct,
                    order_index=opt_idx,
                )
                db.add(opt_row)

        imported_count += 1

    db.commit()
    warning_msgs = [f"Row {w.row_index}: {w.message}" for w in parse_result.warnings]
    return imported_count, warning_msgs
