"""Routers for Global Skill Taxonomy, Admin Management, Catalog, and Class Bindings.

- Admin Router: CRUD for Skill Groups, Sub-skills, and Dreyfus Rubrics.
- Catalog Router: Public tree hierarchy of all skills for trainers to browse.
- Class Router: Assign/unassign existing skills to a specific class.
"""

from __future__ import annotations

import re
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.core.deps import get_current_user, get_db, require_admin
from app.models.course import Class
from app.models.document import Document, SyllabusUnit
from app.models.skill import ClassSkill, Skill, SkillGroup, SkillLevelRubric
from app.models.user import User
from app.schemas.skill import (
    ClassSkillAssignPayload,
    ClassSkillMatrixRead,
    SkillCourseRead,
    SkillCreate,
    SkillGroupCreate,
    SkillGroupRead,
    SkillGroupUpdate,
    SkillLevelRubricCreate,
    SkillLevelRubricRead,
    SkillLevelRubricUpdate,
    SkillRead,
    SkillRecommendationRead,
    SkillRubricGenerateRequest,
    SkillRubricGenerateResponse,
    SkillStarPayload,
    SkillTreeGroup,
    SkillUpdate,
    StudentAchievementsRead,
    StudentClassSkillClassesRead,
)
from app.services import course_service, skill_profile_service, user_service
from app.services.skill_taxonomy_service import (
    evaluate_skill_proficiency,
    generate_draft_rubrics,
    normalize_skill_code,
)

DEFAULT_THRESHOLDS = {
    "NO_EXPERIENCE": 80,
    "BASIC": 75,
    "INTERMEDIATE": 70,
    "ADVANCED": 65,
    "EXPERT": 60,
}

DEFAULT_RUBRIC_DESCRIPTIONS = {
    "NO_EXPERIENCE": "The individual with no experience or no understanding to perform the task.",
    "BASIC": "Understands the foundational purpose and basic use cases of the skill. Possesses basic theoretical knowledge of core principles and can perform very simple, guided tasks using standard templates, but requires significant guidance for customization.",
    "INTERMEDIATE": "Demonstrates a working understanding of core concepts and functionalities. Able to independently apply core mechanisms to build standard workflows and resolve common implementation issues with occasional assistance on complex configurations.",
    "ADVANCED": "Exhibits strong proficiency in designing and building complex workflows and pipelines tailored to specific requirements. Capable of developing custom components, optimizing execution performance, and providing guidance and mentorship on best practices.",
    "EXPERT": "Mastery of the skill with near-flawless execution. Considered an authoritative expert, establishing architectural standards, creating innovative production-grade solutions, and actively contributing to community or organizational thought leadership.",
}

# ============================================================================
# Helpers
# ============================================================================

def _require_class_teacher(db: Session, user: User, class_id: uuid.UUID) -> Class:
    """Allow admins, the primary trainer, or co-trainers of this class."""
    section = course_service.get_class(db, class_id)
    if section is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Class not found.")
    role = (user_service.role_name_of(user) or "").upper()
    if role == "ADMIN":
        return section
    if role == "TRAINER" and section.id in course_service.class_ids_for_trainer(db, user.id):
        return section
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Only an administrator or a trainer of this class can manage skills.",
    )


def _serialize_skill(db: Session, skill: Skill, is_starred: bool = False) -> SkillRead:
    # Query integrated courses / classes
    stmt_courses = (
        select(Class, User.full_name, ClassSkill.created_at)
        .join(ClassSkill, ClassSkill.class_id == Class.id)
        .outerjoin(User, User.id == Class.trainer_id)
        .where(ClassSkill.skill_id == skill.id)
        .order_by(Class.code)
    )
    course_rows = db.execute(stmt_courses).all()
    courses = [
        SkillCourseRead(
            class_id=cls.id,
            class_code=cls.code,
            class_name=cls.name,
            trainer_name=full_name,
            semester=cls.semester,
            academic_year=cls.academic_year,
            assigned_at=created_at,
        )
        for cls, full_name, created_at in course_rows
    ]

    # Include legacy bound class if not already present
    if skill.class_id and not any(c.class_id == skill.class_id for c in courses):
        legacy_row = db.execute(
            select(Class, User.full_name)
            .outerjoin(User, User.id == Class.trainer_id)
            .where(Class.id == skill.class_id)
        ).first()
        if legacy_row:
            cls, full_name = legacy_row
            courses.append(
                SkillCourseRead(
                    class_id=cls.id,
                    class_code=cls.code,
                    class_name=cls.name,
                    trainer_name=full_name,
                    semester=cls.semester,
                    academic_year=cls.academic_year,
                    assigned_at=skill.created_at,
                )
            )

    if skill.display_id and skill.display_id.strip():
        display_id = skill.display_id.strip()
    else:
        display_id = "1"

    return SkillRead(
        id=skill.id,
        display_id=display_id,
        group_id=skill.group_id,
        group_name=skill.group.name if skill.group else None,
        is_starred=is_starred,
        code=skill.code,
        name=skill.name,
        domain=skill.domain,
        sub_domain=skill.sub_domain,
        skill_family=skill.skill_family,
        classification=skill.classification,
        category=skill.category,
        description=skill.description,
        created_at=skill.created_at,
        updated_at=skill.updated_at,
        rubrics=[SkillLevelRubricRead.model_validate(r) for r in skill.rubrics],
        courses=courses,
    )


# ============================================================================
# 1. ADMIN SKILL TAXONOMY ROUTER (/api/admin/skills)
# ============================================================================

admin_skills_router = APIRouter(
    prefix="/api/admin/skills",
    tags=["admin-skills"],
    dependencies=[Depends(require_admin)],
)


# --- Skill Groups (Top-level domains) ---

@admin_skills_router.get("/groups", response_model=list[SkillGroupRead])
def admin_list_groups(db: Session = Depends(get_db)) -> list[SkillGroupRead]:
    """List all top-level skill groups with their count of sub-skills."""
    stmt = (
        select(SkillGroup, func.count(Skill.id).label("skills_count"))
        .outerjoin(Skill, Skill.group_id == SkillGroup.id)
        .group_by(SkillGroup.id)
        .order_by(SkillGroup.code)
    )
    results = db.execute(stmt).all()
    output: list[SkillGroupRead] = []
    for group, count in results:
        read_obj = SkillGroupRead.model_validate(group)
        read_obj.skills_count = count
        output.append(read_obj)
    return output


@admin_skills_router.post("/groups", response_model=SkillGroupRead, status_code=status.HTTP_201_CREATED)
def admin_create_group(payload: SkillGroupCreate, db: Session = Depends(get_db)) -> SkillGroupRead:
    """Create a new top-level skill group (e.g., JAVA, PYTHON, SQL)."""
    code = payload.code.strip().upper()
    existing = db.scalar(select(SkillGroup).where(SkillGroup.code == code))
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Skill group '{code}' already exists.")

    group = SkillGroup(
        code=code,
        name=payload.name.strip(),
        description=payload.description.strip() if payload.description else None,
    )
    db.add(group)
    db.commit()
    db.refresh(group)
    read_obj = SkillGroupRead.model_validate(group)
    read_obj.skills_count = 0
    return read_obj


@admin_skills_router.patch("/groups/{group_id}", response_model=SkillGroupRead)
def admin_update_group(group_id: uuid.UUID, payload: SkillGroupUpdate, db: Session = Depends(get_db)) -> SkillGroupRead:
    """Update a skill group's display name or description."""
    group = db.scalar(select(SkillGroup).where(SkillGroup.id == group_id))
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill group not found.")

    if payload.name is not None:
        group.name = payload.name.strip()
    if payload.description is not None:
        group.description = payload.description.strip() if payload.description else None

    db.commit()
    db.refresh(group)
    count = db.scalar(select(func.count(Skill.id)).where(Skill.group_id == group_id)) or 0
    read_obj = SkillGroupRead.model_validate(group)
    read_obj.skills_count = count
    return read_obj


@admin_skills_router.delete("/groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
def admin_delete_group(group_id: uuid.UUID, db: Session = Depends(get_db)) -> None:
    """Delete a skill group and cascade delete all its sub-skills."""
    group = db.scalar(select(SkillGroup).where(SkillGroup.id == group_id))
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill group not found.")
    db.delete(group)
    db.commit()


# --- Sub-skills Management ---

@admin_skills_router.get("", response_model=list[SkillRead])
def admin_list_skills(
    group_id: Annotated[uuid.UUID | None, Query(description="Filter by group ID")] = None,
    search: Annotated[str | None, Query(description="Search in code or name")] = None,
    db: Session = Depends(get_db),
) -> list[SkillRead]:
    """List all global sub-skills with their Dreyfus rubrics and course integration."""
    stmt = (
        select(Skill)
        .options(selectinload(Skill.rubrics), selectinload(Skill.group))
        .order_by(Skill.code)
    )
    if group_id:
        stmt = stmt.where(Skill.group_id == group_id)
    if search:
        pattern = f"%{search.strip()}%"
        stmt = stmt.where(
            (Skill.name.ilike(pattern))
            | (Skill.code.ilike(pattern))
            | (Skill.skill_family.ilike(pattern))
            | (Skill.domain.ilike(pattern))
            | (Skill.sub_domain.ilike(pattern))
            | (Skill.classification.ilike(pattern))
        )

    skills = list(db.scalars(stmt).all())

    def sort_key(s):
        try:
            return (0, int(s.display_id))
        except (ValueError, TypeError):
            return (1, s.display_id or s.code)

    skills.sort(key=sort_key)
    return [_serialize_skill(db, s) for s in skills]


@admin_skills_router.post("/generate-rubric", response_model=SkillRubricGenerateResponse)
def admin_generate_rubric(payload: SkillRubricGenerateRequest) -> SkillRubricGenerateResponse:
    """Generate draft 5-level Dreyfus rubrics for a skill before final approval."""
    rubrics_data = generate_draft_rubrics(
        name=payload.name,
        classification=payload.classification,
        domain=payload.domain,
        sub_domain=payload.sub_domain,
        skill_family=payload.skill_family,
        description=payload.description,
    )
    return SkillRubricGenerateResponse(
        rubrics=[SkillLevelRubricCreate.model_validate(r) for r in rubrics_data]
    )


@admin_skills_router.post("", response_model=SkillRead, status_code=status.HTTP_201_CREATED)
def admin_create_skill(payload: SkillCreate, db: Session = Depends(get_db)) -> SkillRead:
    """Manually create a sub-skill and its 5-level Dreyfus rubrics."""
    try:
        code = normalize_skill_code(payload.code)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    existing = db.scalar(select(Skill).where(Skill.code == code))
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Skill code '{code}' already exists.")

    if payload.group_id:
        group = db.scalar(select(SkillGroup).where(SkillGroup.id == payload.group_id))
        if not group:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Referenced skill group not found.")

    if payload.display_id and payload.display_id.strip():
        display_id = payload.display_id.strip()
    else:
        # Sequential ID starting from 1
        count = db.scalar(select(func.count(Skill.id))) or 0
        display_id = str(count + 1)

    skill = Skill(
        group_id=payload.group_id,
        display_id=display_id,
        code=code,
        name=payload.name.strip(),
        domain=payload.domain.strip() if payload.domain else None,
        sub_domain=payload.sub_domain.strip() if payload.sub_domain else None,
        skill_family=payload.skill_family.strip() if payload.skill_family else None,
        classification=payload.classification.strip() if payload.classification else None,
        category=payload.category.strip().upper() if payload.category else "GENERAL",
        description=payload.description.strip() if payload.description else None,
    )
    db.add(skill)
    db.flush()

    provided_levels = {r.level.upper(): r for r in payload.rubrics}
    for lvl, default_pct in DEFAULT_THRESHOLDS.items():
        if lvl in provided_levels:
            r_in = provided_levels[lvl]
            rubric = SkillLevelRubric(
                skill_id=skill.id,
                level=lvl,
                description=r_in.description.strip(),
                threshold_pct=r_in.threshold_pct or default_pct,
            )
        else:
            rubric = SkillLevelRubric(
                skill_id=skill.id,
                level=lvl,
                description=DEFAULT_RUBRIC_DESCRIPTIONS[lvl],
                threshold_pct=default_pct,
            )
        db.add(rubric)

    db.commit()
    db.refresh(skill)
    loaded = db.scalar(
        select(Skill)
        .where(Skill.id == skill.id)
        .options(selectinload(Skill.rubrics), selectinload(Skill.group))
    )
    return _serialize_skill(db, loaded or skill)


@admin_skills_router.get("/{skill_id}", response_model=SkillRead)
def admin_get_skill(skill_id: uuid.UUID, db: Session = Depends(get_db)) -> SkillRead:
    """Get single sub-skill details with all 5 rubrics and integrated courses."""
    skill = db.scalar(
        select(Skill)
        .where(Skill.id == skill_id)
        .options(selectinload(Skill.rubrics), selectinload(Skill.group))
    )
    if not skill:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found.")
    return _serialize_skill(db, skill)


@admin_skills_router.patch("/{skill_id}", response_model=SkillRead)
def admin_update_skill(skill_id: uuid.UUID, payload: SkillUpdate, db: Session = Depends(get_db)) -> SkillRead:
    """Update a sub-skill metadata."""
    skill = db.scalar(
        select(Skill)
        .where(Skill.id == skill_id)
        .options(selectinload(Skill.rubrics), selectinload(Skill.group))
    )
    if not skill:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found.")

    if payload.name is not None:
        skill.name = payload.name.strip()
    if payload.display_id is not None:
        skill.display_id = payload.display_id.strip()
    if payload.group_id is not None:
        skill.group_id = payload.group_id
    if payload.domain is not None:
        skill.domain = payload.domain.strip()
    if payload.sub_domain is not None:
        skill.sub_domain = payload.sub_domain.strip()
    if payload.skill_family is not None:
        skill.skill_family = payload.skill_family.strip()
    if payload.classification is not None:
        skill.classification = payload.classification.strip()
    if payload.category is not None:
        skill.category = payload.category.strip().upper()
    if payload.description is not None:
        skill.description = payload.description.strip() if payload.description else None

    db.commit()
    db.refresh(skill)
    return _serialize_skill(db, skill)


@admin_skills_router.delete("/{skill_id}", status_code=status.HTTP_204_NO_CONTENT)
def admin_delete_skill(skill_id: uuid.UUID, db: Session = Depends(get_db)) -> None:
    """Delete a sub-skill and its rubrics."""
    skill = db.scalar(select(Skill).where(Skill.id == skill_id))
    if not skill:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found.")
    db.delete(skill)
    db.commit()


@admin_skills_router.put("/{skill_id}/rubrics/{level}", response_model=SkillLevelRubricRead)
def admin_upsert_rubric(
    skill_id: uuid.UUID,
    level: str,
    payload: SkillLevelRubricUpdate,
    db: Session = Depends(get_db),
) -> SkillLevelRubric:
    """Manually update or define rubric description & threshold percentage for a level."""
    level_upper = level.upper()
    if level_upper not in DEFAULT_THRESHOLDS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid proficiency level.")

    skill = db.scalar(select(Skill).where(Skill.id == skill_id))
    if not skill:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found.")

    rubric = db.scalar(
        select(SkillLevelRubric).where(
            SkillLevelRubric.skill_id == skill_id,
            SkillLevelRubric.level == level_upper,
        )
    )

    if not rubric:
        if not payload.description:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Rubric description is required.")
        rubric = SkillLevelRubric(
            skill_id=skill_id,
            level=level_upper,
            description=payload.description.strip(),
            threshold_pct=payload.threshold_pct or DEFAULT_THRESHOLDS[level_upper],
        )
        db.add(rubric)
    else:
        if payload.description is not None:
            rubric.description = payload.description.strip()
        if payload.threshold_pct is not None:
            rubric.threshold_pct = payload.threshold_pct

    db.commit()
    db.refresh(rubric)
    return rubric


# ============================================================================
# 2. CATALOG ROUTER (/api/skills/catalog)
# ============================================================================

catalog_router = APIRouter(prefix="/api/skills", tags=["skills-catalog"])


@catalog_router.get("/catalog", response_model=list[SkillTreeGroup])
def get_skills_catalog(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[SkillTreeGroup]:
    """Return the global skill taxonomy tree (Groups -> Sub-skills -> Rubrics)."""
    groups = db.scalars(
        select(SkillGroup)
        .options(
            selectinload(SkillGroup.skills).selectinload(Skill.rubrics),
            selectinload(SkillGroup.skills).selectinload(Skill.group),
        )
        .order_by(SkillGroup.code)
    ).all()

    output: list[SkillTreeGroup] = []
    for g in groups:
        # Sort skills within group by display_id numerically
        group_skills = list(g.skills)
        def sort_key(s):
            try:
                return (0, int(s.display_id))
            except (ValueError, TypeError):
                return (1, s.display_id or s.code)
        group_skills.sort(key=sort_key)

        tree_group = SkillTreeGroup(
            id=g.id,
            code=g.code,
            name=g.name,
            description=g.description,
            skills=[_serialize_skill(db, s) for s in group_skills],
        )
        output.append(tree_group)
    return output


# ============================================================================
# 3. CLASS SKILLS ROUTER (/api/classes/{class_id}/skills)
# ============================================================================

router = APIRouter(prefix="/api/classes/{class_id}/skills", tags=["class-skills"])


@router.get("", response_model=list[SkillRead])
def list_class_skills(
    class_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[SkillRead]:
    """List all global skills assigned to this class."""
    _require_class_teacher(db, user, class_id)

    # 1. Fetch skills linked via class_skill association
    stmt_assigned = (
        select(Skill)
        .join(ClassSkill, ClassSkill.skill_id == Skill.id)
        .where(ClassSkill.class_id == class_id)
        .options(selectinload(Skill.rubrics), selectinload(Skill.group))
        .order_by(Skill.category, Skill.code)
    )
    assigned_skills = list(db.scalars(stmt_assigned).all())

    # 2. Also include legacy skills where skill.class_id == class_id
    stmt_legacy = (
        select(Skill)
        .where(Skill.class_id == class_id)
        .options(selectinload(Skill.rubrics), selectinload(Skill.group))
        .order_by(Skill.category, Skill.code)
    )
    legacy_skills = list(db.scalars(stmt_legacy).all())

    # 3. Build starred mapping
    starred_rows = db.execute(
        select(ClassSkill.skill_id, ClassSkill.is_starred).where(ClassSkill.class_id == class_id)
    ).all()
    starred_map = {row[0]: bool(row[1]) for row in starred_rows}

    seen_ids = set()
    combined: list[Skill] = []
    for s in assigned_skills + legacy_skills:
        if s.id not in seen_ids:
            seen_ids.add(s.id)
            combined.append(s)

    return [_serialize_skill(db, s, is_starred=starred_map.get(s.id, False)) for s in combined]


@router.post("/assign", response_model=list[SkillRead], status_code=status.HTTP_200_OK)
def assign_skills_to_class(
    class_id: uuid.UUID,
    payload: ClassSkillAssignPayload,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[SkillRead]:
    """Assign existing skills from the global catalog into this class."""
    _require_class_teacher(db, user, class_id)

    if not payload.skill_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No skills selected.")

    skills = db.scalars(select(Skill).where(Skill.id.in_(payload.skill_ids))).all()
    found_ids = {s.id for s in skills}
    missing = set(payload.skill_ids) - found_ids
    if missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Skills not found in catalog: {list(missing)}",
        )

    existing_assignments = set(
        db.scalars(
            select(ClassSkill.skill_id).where(ClassSkill.class_id == class_id)
        ).all()
    )

    for sid in payload.skill_ids:
        if sid not in existing_assignments:
            db.add(ClassSkill(class_id=class_id, skill_id=sid))

    db.commit()
    return list_class_skills(class_id, db, user)


@router.delete("/{skill_id}", status_code=status.HTTP_204_NO_CONTENT)
def unassign_skill_from_class(
    class_id: uuid.UUID,
    skill_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    """Unassign a skill from this class."""
    _require_class_teacher(db, user, class_id)

    assignment = db.scalar(
        select(ClassSkill).where(ClassSkill.class_id == class_id, ClassSkill.skill_id == skill_id)
    )
    if assignment:
        db.delete(assignment)

    legacy = db.scalar(
        select(Skill).where(Skill.id == skill_id, Skill.class_id == class_id)
    )
    if legacy:
        legacy.class_id = None

    db.commit()


@router.patch("/{skill_id}/star", response_model=SkillRead)
def toggle_skill_star(
    class_id: uuid.UUID,
    skill_id: uuid.UUID,
    payload: SkillStarPayload | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> SkillRead:
    """Toggle or set is_starred status for a skill in this class."""
    _require_class_teacher(db, user, class_id)

    assignment = db.scalar(
        select(ClassSkill).where(ClassSkill.class_id == class_id, ClassSkill.skill_id == skill_id)
    )
    if not assignment:
        # If not assigned yet, automatically assign and star
        assignment = ClassSkill(class_id=class_id, skill_id=skill_id, is_starred=True)
        db.add(assignment)
    else:
        if payload and payload.is_starred is not None:
            assignment.is_starred = payload.is_starred
        else:
            assignment.is_starred = not assignment.is_starred

    db.commit()
    db.refresh(assignment)

    skill = db.scalar(
        select(Skill)
        .where(Skill.id == skill_id)
        .options(selectinload(Skill.rubrics), selectinload(Skill.group))
    )
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")

    return _serialize_skill(db, skill, is_starred=assignment.is_starred)


@router.get("/recommendations", response_model=list[SkillRecommendationRead])
def get_skill_recommendations(
    class_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[SkillRecommendationRead]:
    """Analyze course syllabus and materials to recommend core skills for this class."""
    _require_class_teacher(db, user, class_id)

    clazz = db.scalar(select(Class).where(Class.id == class_id))
    if not clazz:
        raise HTTPException(status_code=404, detail="Class not found")

    # Fetch syllabus units and documents
    syllabus_units = list(
        db.scalars(
            select(SyllabusUnit).where(SyllabusUnit.class_id == class_id).order_by(SyllabusUnit.unit_number.asc())
        ).all()
    )
    docs = list(
        db.scalars(
            select(Document).where(Document.class_id == class_id)
        ).all()
    )

    # Assigned and starred sets
    class_skills = list(
        db.scalars(
            select(ClassSkill).where(ClassSkill.class_id == class_id)
        ).all()
    )
    assigned_ids = {cs.skill_id for cs in class_skills}
    starred_ids = {cs.skill_id for cs in class_skills if cs.is_starred}

    # All catalog skills
    all_skills = list(
        db.scalars(select(Skill).options(selectinload(Skill.group)).order_by(Skill.category, Skill.code)).all()
    )

    # Detect Course Technology Anchor (e.g., C++, Java, Python, AI) to prevent cross-language false matches
    course_anchor_text = f"{clazz.code} {clazz.name}".lower()
    for u in syllabus_units:
        course_anchor_text += f" {u.unit_title} {u.description or ''}"

    course_anchor = None
    if any(k in course_anchor_text for k in ["c++", "cpp"]):
        course_anchor = "CPP"
    elif any(k in course_anchor_text for k in ["java", "spring", "jvm"]) and not any(k in course_anchor_text for k in ["javascript"]):
        course_anchor = "JAVA"
    elif any(k in course_anchor_text for k in ["python", "fastapi", "django"]):
        course_anchor = "PYTHON"
    elif any(k in course_anchor_text for k in ["prompt engineering", "chatgpt", "copilot", "ai for work", "notebooklm"]):
        course_anchor = "AI_WORK"

    # Specific curriculum concept keywords for precise outcome alignment
    SKILL_CONCEPT_MAP: dict[str, list[str]] = {
        "CPP_POINTERS_MEMORY": ["pointer", "pointers", "references", "reference", "dereference", "dynamic memory"],
        "CPP_STL": ["stl", "vector", "std::string", "std::vector", "collections", "container", "iterator"],
        "CPP_OOP_PILLARS": ["oop", "classes", "class", "inheritance", "polymorphism", "encapsulation"],
        "CPP_VALGRIND": ["valgrind", "gdb", "debugging", "debugger", "debug"],
        "CPP_CMAKE": ["cmake", "compiler flags", "compile", "c++17", "build tool"],
        "SYSTEMS_MEMORY_MANAGEMENT_IN_C": ["memory management", "dynamic memory", "memory", "allocation", "stack and heap", "memory leak", "new and delete"],
        "JAVA_OOP": ["oop", "classes", "inheritance", "polymorphism", "encapsulation", "java classes"],
        "JAVA_MAVEN": ["maven", "pom.xml", "build lifecycle", "dependencies"],
        "JAVA_GRADLE": ["gradle", "build.gradle", "task automation"],
        "JAVA_SPRING_BOOT": ["spring boot", "dependency injection", "spring framework"],
        "JAVA_HIBERNATE": ["hibernate", "jpa", "orm", "entity mapping"],
        "JAVA_CONCURRENCY": ["jvm concurrency", "multithreading", "thread pool", "executor"],
        "JAVA_SECURITY": ["spring security", "oauth2", "jwt", "authentication"],
        "PY_FASTAPI": ["fastapi", "rest api", "pydantic", "uvicorn", "async api"],
        "PY_DATA_ANALYSIS": ["data analysis", "numpy", "exploratory data analysis", "cleaning"],
        "PY_PYTEST": ["pytest", "unit testing", "fixtures", "assertions"],
        "PY_LANGCHAIN": ["langchain", "prompt engineering", "prompting", "agents", "llm chains", "copilot"],
        "AI_KERAS": ["tensorflow", "keras", "deep learning", "neural networks"],
        "AI_PYTORCH": ["pytorch", "deep learning", "tensors", "neural networks"],
        "AI_SCIKIT_LEARN": ["scikit", "machine learning", "classification", "regression"],
        "AI_RAG_PIPELINE": ["rag", "retrieval-augmented", "vector store", "embeddings"],
        "AI_HUGGINGFACE": ["hugging face", "transformers", "pretrained models", "nlp"],
        "AI_OLLAMA": ["ollama", "local llm", "chatgpt", "prompt engineering"],
        "DEVOPS_GIT": ["git", "github", "version control", "commits", "repository", "copilot"],
        "DEVOPS_DOCKER": ["docker", "containerization", "dockerfile", "containers"],
    }

    STOP_WORDS = {
        "in", "on", "at", "to", "for", "with", "by", "from", "as", "and", "or", "an", "the",
        "programming", "language", "software", "development", "concepts", "concept",
        "system", "systems", "design", "engineering", "tool", "tools", "basic", "basics",
        "advanced", "fundamentals", "practice", "assignment", "test", "exam", "final",
        "project", "learning", "understanding", "application", "data", "manage", "package",
        "framework", "library", "standard", "c++", "cpp", "build", "full", "stack", "server",
        "flow", "code", "core",
    }

    recommendations: list[SkillRecommendationRead] = []

    for skill in all_skills:
        # Exclude skills that are already assigned to this class
        if skill.id in assigned_ids:
            continue

        # 1. Strict Tech-Stack Boundary Check: reject incompatible language groups
        group_code = skill.group.code if skill.group else ""
        skill_name_lower = skill.name.lower()

        if course_anchor == "CPP":
            if group_code in ["JAVA", "PYTHON", "WEB_FRONTEND", "AI_ML", "DATABASE"]:
                continue
            if any(bad in skill_name_lower for bad in ["(java)", "(python)", "typescript", "react", "css", "sql", "linux shell"]):
                continue
        elif course_anchor == "JAVA":
            if group_code in ["SYSTEMS", "PYTHON", "WEB_FRONTEND", "AI_ML"]:
                continue
            if any(bad in skill_name_lower for bad in ["(c++)", "(python)", "c/c++"]):
                continue
        elif course_anchor == "PYTHON":
            if group_code in ["SYSTEMS", "JAVA", "WEB_FRONTEND"]:
                continue
        elif course_anchor == "AI_WORK":
            if group_code in ["SYSTEMS", "JAVA", "WEB_FRONTEND", "DATABASE"]:
                continue
            if any(bad in skill_name_lower for bad in ["(c++)", "(java)", "c/c++", "socket", "linux shell", "ansible", "terraform"]):
                continue

        # 2. Extract distinctive concept keywords
        concepts = SKILL_CONCEPT_MAP.get(skill.code, [])
        if not concepts:
            concepts = [w for w in re.findall(r"[a-z0-9#+]{3,}", skill_name_lower) if w not in STOP_WORDS]
        if not concepts:
            continue

        best_unit: SyllabusUnit | None = None
        best_score = 0
        matched_concept = None
        matched_outcome_evidence = None

        for u in syllabus_units:
            outcome_desc = (u.description or "").lower()
            title_text = u.unit_title.lower()
            content_text = u.content.lower()

            for c in concepts:
                # Direct outcome description match has highest priority (Chuẩn đầu ra)
                if c in outcome_desc:
                    score = 60
                    if score > best_score:
                        best_score = score
                        best_unit = u
                        matched_concept = c
                        matched_outcome_evidence = f"Unit outcome: '{u.description}'"
                # Session topic match
                elif c in content_text:
                    score = 30
                    if score > best_score:
                        best_score = score
                        best_unit = u
                        matched_concept = c
                        matched_outcome_evidence = f"Session topic matching '{c}'"
                # Unit title match
                elif c in title_text:
                    score = 25
                    if score > best_score:
                        best_score = score
                        best_unit = u
                        matched_concept = c
                        matched_outcome_evidence = f"Unit title '{u.unit_title}'"

        if best_unit and best_score >= 25:
            unit_number = best_unit.unit_number
            unit_title = f"Unit {best_unit.unit_number}: {best_unit.unit_title}"
            matched_doc_name = (
                best_unit.document.file_name if best_unit.document else (docs[0].file_name if docs else "Course Syllabus")
            )

            eval_res = evaluate_skill_proficiency(
                course_code=clazz.code,
                course_name=clazz.name,
                unit_number=unit_number,
                unit_title=best_unit.unit_title,
                unit_description=best_unit.description,
                unit_content=best_unit.content,
                skill_name=skill.name,
                skill_code=skill.code,
            )

            evidence_text = matched_outcome_evidence or f"matches '{matched_concept}'"
            reason = f"Directly aligned with {unit_title} ({evidence_text}). Target milestone: {eval_res.level_title}."
            progression = f"Completing {unit_title} achieves {eval_res.level_title} ({eval_res.level_sub}). {eval_res.reason}"

            recommendations.append(
                SkillRecommendationRead(
                    skill_id=skill.id,
                    skill_code=skill.code,
                    skill_name=skill.name,
                    display_id=skill.display_id,
                    domain=skill.domain,
                    sub_domain=skill.sub_domain,
                    skill_family=skill.skill_family,
                    category=skill.category,
                    description=skill.description,
                    match_score=best_score,
                    matched_document=matched_doc_name,
                    target_unit_number=unit_number,
                    target_unit_title=unit_title,
                    target_level=eval_res.level_key,
                    target_level_index=eval_res.level_index,
                    target_level_title=eval_res.level_title,
                    target_level_sub=eval_res.level_sub,
                    level_progression=progression,
                    reason=reason,
                    is_assigned=skill.id in assigned_ids,
                    is_starred=skill.id in starred_ids,
                )
            )

    # Sort primarily by target unit number (pedagogical progression), then display_id
    recommendations.sort(
        key=lambda r: (
            r.target_unit_number if r.target_unit_number is not None else 999,
            int(r.display_id) if r.display_id and r.display_id.isdigit() else 9999,
            r.skill_name,
        )
    )
    return recommendations[:8]


# ============================================================================
# 4. Student profile & teacher attainment matrix (/api/skills)
# ============================================================================

skill_profile_router = APIRouter(prefix="/api/skills", tags=["skill-profile"])


def _require_student(user: User) -> None:
    role = (user_service.role_name_of(user) or "").upper()
    if role != "STUDENT":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a student can read their own skill profile.",
        )


@skill_profile_router.get("/me/achievements", response_model=StudentAchievementsRead)
def my_skill_achievements(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> StudentAchievementsRead:
    """Skills the caller actually attained; identity always comes from the token."""
    _require_student(user)
    return StudentAchievementsRead(
        skills=skill_profile_service.list_student_achievements(db, user.id)
    )


@skill_profile_router.get("/me/classes", response_model=StudentClassSkillClassesRead)
def my_class_skills(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> StudentClassSkillClassesRead:
    """Assigned class skills, including skills the caller has not assessed yet."""
    _require_student(user)
    return StudentClassSkillClassesRead(
        classes=skill_profile_service.list_student_class_skills(db, user.id)
    )


@skill_profile_router.get(
    "/classes/{class_id}/matrix", response_model=ClassSkillMatrixRead
)
def class_skill_matrix(
    class_id: uuid.UUID,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 50,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ClassSkillMatrixRead:
    """Global attainment matrix for a class the caller teaches or administers."""
    _require_class_teacher(db, user, class_id)
    try:
        return skill_profile_service.teacher_skill_matrix(
            db, class_id, page=page, page_size=page_size
        )
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
