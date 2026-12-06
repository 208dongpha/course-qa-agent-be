"""Read models for the student skill profile and the teacher class matrix (AI-205).

The attainment table stores one row per student/skill with the highest level
ever assessed. These readers never recompute levels: they only expose what the
grading transaction already persisted.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.models.course import Class, Enrollment
from app.models.quiz import Quiz, QuizAttempt, QuizQuestion
from app.models.skill import ClassSkill, Skill, SkillGroup, StudentSkillAttainment
from app.models.user import User
from app.schemas.skill import (
    AttainmentEvidenceRead,
    ClassMatrixCellRead,
    ClassMatrixRowRead,
    ClassMatrixSkillRead,
    ClassMatrixStudentRead,
    ClassSkillMatrixRead,
    StudentAchievementRead,
    StudentClassSkillRead,
    StudentClassSkillsRead,
)


def _skill_sort_key(skill: Skill) -> tuple[str, str, str]:
    return (
        (skill.group.code if skill.group else "") or "",
        skill.code,
        str(skill.id),
    )


def class_skill_rows(
    db: Session, class_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[Skill]]:
    """All skills assigned to the classes, batch-loaded and de-duplicated.

    Includes the legacy ``skill.class_id`` binding as well as ``class_skill`` so
    older classes keep their taxonomy. Ordered deterministically by group code
    then skill code.
    """

    if not class_ids:
        return {}
    assigned = db.execute(
        select(Skill, ClassSkill.class_id)
        .join(ClassSkill, ClassSkill.skill_id == Skill.id)
        .where(ClassSkill.class_id.in_(class_ids))
        .options(selectinload(Skill.group))
        .order_by(Skill.category, Skill.code)
    ).all()
    legacy = (
        db.execute(
            select(Skill)
            .where(Skill.class_id.in_(class_ids))
            .options(selectinload(Skill.group))
            .order_by(Skill.category, Skill.code)
        )
        .scalars()
        .all()
    )

    mapping: dict[uuid.UUID, list[Skill]] = {cid: [] for cid in class_ids}
    seen: dict[uuid.UUID, set[uuid.UUID]] = {cid: set() for cid in class_ids}
    for skill, class_id in assigned:
        if skill.id in seen[class_id]:
            continue
        seen[class_id].add(skill.id)
        mapping[class_id].append(skill)
    for skill in legacy:
        class_id = skill.class_id
        if class_id is None or class_id not in mapping or skill.id in seen[class_id]:
            continue
        seen[class_id].add(skill.id)
        mapping[class_id].append(skill)
    for skills in mapping.values():
        skills.sort(key=_skill_sort_key)
    return mapping


def _attainments_by_skill(
    db: Session, student_ids: list[uuid.UUID], skill_ids: list[uuid.UUID]
) -> dict[tuple[uuid.UUID, uuid.UUID], StudentSkillAttainment]:
    if not student_ids or not skill_ids:
        return {}
    rows = (
        db.execute(
            select(StudentSkillAttainment).where(
                StudentSkillAttainment.student_id.in_(student_ids),
                StudentSkillAttainment.skill_id.in_(skill_ids),
            )
        )
        .scalars()
        .all()
    )
    return {(row.student_id, row.skill_id): row for row in rows}


def _assessed_skill_pairs(
    db: Session, student_ids: list[uuid.UUID], skill_ids: list[uuid.UUID]
) -> set[tuple[uuid.UUID, uuid.UUID]]:
    """Student/skill pairs that at least one fully graded attempt covered.

    This is derived from graded attempts and the real ``question.skill_id``;
    it never creates attainment rows and never recomputes levels.
    """

    if not student_ids or not skill_ids:
        return set()
    rows = db.execute(
        select(QuizAttempt.student_id, QuizQuestion.skill_id)
        .join(QuizQuestion, QuizQuestion.quiz_id == QuizAttempt.quiz_id)
        .where(
            QuizAttempt.student_id.in_(student_ids),
            QuizAttempt.status.in_(("SUBMITTED", "EXPIRED")),
            QuizAttempt.graded_at.is_not(None),
            QuizQuestion.skill_id.in_(skill_ids),
        )
        .distinct()
    ).all()
    return {
        (student_id, skill_id)
        for student_id, skill_id in rows
        if skill_id is not None
    }


def _attainment_status(
    has_attainment: bool, assessed: bool
) -> str:
    if has_attainment:
        return "ATTAINED"
    if assessed:
        return "NOT_ATTAINED"
    return "NOT_ASSESSED"


def list_student_achievements(
    db: Session, student_id: uuid.UUID
) -> list[StudentAchievementRead]:
    """Only the skills this student actually attained; one row per skill."""

    rows = db.execute(
        select(
            StudentSkillAttainment,
            Skill,
            SkillGroup,
            Quiz,
            Class,
            QuizAttempt,
        )
        .join(Skill, Skill.id == StudentSkillAttainment.skill_id)
        .outerjoin(SkillGroup, SkillGroup.id == Skill.group_id)
        .outerjoin(QuizAttempt, QuizAttempt.id == StudentSkillAttainment.attempt_id)
        .outerjoin(Quiz, Quiz.id == QuizAttempt.quiz_id)
        .outerjoin(Class, Class.id == StudentSkillAttainment.class_id)
        .where(StudentSkillAttainment.student_id == student_id)
        .order_by(func.coalesce(SkillGroup.code, ""), Skill.code)
    ).all()

    achievements: list[StudentAchievementRead] = []
    for attainment, skill, group, quiz, clazz, attempt in rows:
        score = (
            float(attempt.total_score)
            if attempt is not None and attempt.total_score is not None
            else None
        )
        max_score = (
            float(attempt.max_score)
            if attempt is not None and attempt.max_score is not None
            else None
        )
        percentage = (
            round(score / max_score * 100, 2)
            if score is not None and max_score is not None and max_score > 0
            else None
        )
        evidence = None
        if clazz is not None or quiz is not None or attempt is not None:
            evidence = AttainmentEvidenceRead(
                class_id=clazz.id if clazz else None,
                class_code=clazz.code if clazz else None,
                class_name=clazz.name if clazz else None,
                quiz_title=quiz.title if quiz else None,
                score=score,
                max_score=max_score,
                percentage=percentage,
            )
        achievements.append(
            StudentAchievementRead(
                skill_id=skill.id,
                code=skill.code,
                name=skill.name,
                group_name=group.name if group else None,
                level=attainment.level,
                attained_at=attainment.attained_at,
                evidence=evidence,
            )
        )
    return achievements


def list_student_class_skills(
    db: Session, student_id: uuid.UUID
) -> list[StudentClassSkillsRead]:
    """Class skills for every class the student is actively enrolled in.

    A class with no assigned skill is still returned with an empty list so the
    UI can distinguish "not assessed yet" from "no skills configured".
    """

    classes = (
        db.execute(
            select(Class)
            .join(Enrollment, Enrollment.class_id == Class.id)
            .where(
                Enrollment.student_id == student_id,
                Enrollment.status == "ACTIVE",
                Class.status != "ARCHIVED",
            )
            .order_by(Class.code)
        )
        .scalars()
        .all()
    )
    if not classes:
        return []

    skills_by_class = class_skill_rows(db, [clazz.id for clazz in classes])
    skill_ids = sorted(
        {skill.id for skills in skills_by_class.values() for skill in skills},
        key=str,
    )
    attainments = _attainments_by_skill(db, [student_id], skill_ids)
    assessed_pairs = _assessed_skill_pairs(db, [student_id], skill_ids)

    output: list[StudentClassSkillsRead] = []
    for clazz in classes:
        items: list[StudentClassSkillRead] = []
        for skill in skills_by_class.get(clazz.id, []):
            attainment = attainments.get((student_id, skill.id))
            status = _attainment_status(
                attainment is not None,
                (student_id, skill.id) in assessed_pairs,
            )
            items.append(
                StudentClassSkillRead(
                    skill_id=skill.id,
                    code=skill.code,
                    name=skill.name,
                    group_name=skill.group.name if skill.group else None,
                    description=skill.description,
                    assessed=status != "NOT_ASSESSED",
                    status=status,
                    level=attainment.level if attainment else None,
                    attained_at=attainment.attained_at if attainment else None,
                )
            )
        output.append(
            StudentClassSkillsRead(
                class_id=clazz.id,
                class_code=clazz.code,
                class_name=clazz.name,
                semester=clazz.semester,
                academic_year=clazz.academic_year,
                skills=items,
            )
        )
    return output


def teacher_skill_matrix(
    db: Session, class_id: uuid.UUID, *, page: int, page_size: int
) -> ClassSkillMatrixRead:
    """Global highest attained level for each active student in the class.

    Only levels are returned: no attempt, source class or timestamp. The router
    performs the trainer/admin membership check before calling this reader.
    """

    clazz = db.scalar(select(Class).where(Class.id == class_id))
    if clazz is None:
        raise LookupError("Class not found.")

    skills = class_skill_rows(db, [class_id]).get(class_id, [])

    roster = (
        select(User)
        .join(Enrollment, Enrollment.student_id == User.id)
        .where(
            Enrollment.class_id == class_id,
            Enrollment.status == "ACTIVE",
            User.status == "ACTIVE",
        )
        .order_by(
            User.student_code.is_(None),
            User.student_code,
            User.full_name,
            User.id,
        )
    )
    total_students = db.scalar(
        select(func.count(User.id))
        .join(Enrollment, Enrollment.student_id == User.id)
        .where(
            Enrollment.class_id == class_id,
            Enrollment.status == "ACTIVE",
            User.status == "ACTIVE",
        )
    ) or 0
    students = (
        db.execute(roster.offset((page - 1) * page_size).limit(page_size))
        .scalars()
        .all()
    )

    attainments = _attainments_by_skill(
        db,
        [student.id for student in students],
        [skill.id for skill in skills],
    )
    assessed_pairs = _assessed_skill_pairs(
        db,
        [student.id for student in students],
        [skill.id for skill in skills],
    )

    rows: list[ClassMatrixRowRead] = []
    for student in students:
        cells: list[ClassMatrixCellRead] = []
        for skill in skills:
            attainment = attainments.get((student.id, skill.id))
            status = _attainment_status(
                attainment is not None,
                (student.id, skill.id) in assessed_pairs,
            )
            cells.append(
                ClassMatrixCellRead(
                    skill_id=skill.id,
                    status=status,
                    level=attainment.level if attainment else None,
                )
            )
        rows.append(ClassMatrixRowRead(student_id=student.id, levels=cells))

    return ClassSkillMatrixRead(
        class_id=clazz.id,
        class_code=clazz.code,
        class_name=clazz.name,
        skills=[
            ClassMatrixSkillRead(
                skill_id=skill.id,
                code=skill.code,
                name=skill.name,
                group_name=skill.group.name if skill.group else None,
            )
            for skill in skills
        ],
        students=[
            ClassMatrixStudentRead(
                student_id=student.id,
                student_code=student.student_code,
                full_name=student.full_name,
            )
            for student in students
        ],
        rows=rows,
        page=page,
        page_size=page_size,
        total_students=total_students,
    )
