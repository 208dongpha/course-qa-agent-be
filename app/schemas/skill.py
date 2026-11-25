"""Pydantic schemas for Global Skill Taxonomy, Skill Groups, Rubrics, and Class Assignments."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SkillLevel = Literal[
    "NO_EXPERIENCE",
    "BASIC",
    "INTERMEDIATE",
    "ADVANCED",
    "EXPERT",
    "NOVICE",
    "BEGINNER",
    "COMPETENT",
    "PROFICIENT",
    "MASTER",
]

AttainmentStatus = Literal["NOT_ASSESSED", "NOT_ATTAINED", "ATTAINED"]

LEVEL_NORMALIZATION = {
    "NOVICE": "NO_EXPERIENCE",
    "REMEMBER": "NO_EXPERIENCE",
    "BEGINNER": "BASIC",
    "UNDERSTAND": "BASIC",
    "COMPETENT": "INTERMEDIATE",
    "APPLY": "INTERMEDIATE",
    "PROFICIENT": "ADVANCED",
    "MASTER": "EXPERT",
}


# --- Rubric Schemas ---

class SkillLevelRubricBase(BaseModel):
    level: SkillLevel
    description: str = Field(min_length=1, description="Evaluation scope / tested understanding at this level")
    threshold_pct: int = Field(default=70, ge=1, le=100, description="Passing threshold percentage for this level")

    @field_validator("level", mode="before")
    @classmethod
    def normalize_level(cls, v: Any) -> str:
        if isinstance(v, str):
            return LEVEL_NORMALIZATION.get(v.upper(), v.upper())
        return v


class SkillLevelRubricCreate(SkillLevelRubricBase):
    pass


class SkillLevelRubricUpdate(BaseModel):
    description: str | None = Field(default=None, min_length=1)
    threshold_pct: int | None = Field(default=None, ge=1, le=100)


class SkillLevelRubricRead(SkillLevelRubricBase):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    skill_id: uuid.UUID
    created_at: datetime
    updated_at: datetime


# --- Skill Group Schemas (Top-level domains: Java, Python, SQL) ---

class SkillGroupBase(BaseModel):
    code: str = Field(min_length=1, max_length=50, description="Group code, e.g. JAVA, PYTHON, SQL")
    name: str = Field(min_length=1, max_length=255, description="Display name of the group")
    description: str | None = None


class SkillGroupCreate(SkillGroupBase):
    pass


class SkillGroupUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None


class SkillGroupRead(SkillGroupBase):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: datetime
    updated_at: datetime
    skills_count: int = 0


# --- Skill Course Association Schema ---

class SkillCourseRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    class_id: uuid.UUID
    class_code: str
    class_name: str
    trainer_name: str | None = None
    semester: str
    academic_year: str
    assigned_at: datetime


# --- Skill Schemas (Sub-skills) ---

class SkillBase(BaseModel):
    code: str = Field(min_length=1, max_length=100, description="Unique skill code, e.g. PY_DATA_TYPES")
    display_id: str | None = Field(default=None, max_length=50, description="Numeric or short display ID, e.g. 93869")
    name: str = Field(min_length=1, max_length=255, description="Display name of the skill")
    group_id: uuid.UUID | None = None
    domain: str | None = Field(default=None, max_length=100)
    sub_domain: str | None = Field(default=None, max_length=100)
    skill_family: str | None = Field(default=None, max_length=100)
    classification: str | None = Field(default=None, max_length=50)
    category: str = Field(default="GENERAL", min_length=1, max_length=100)
    description: str | None = None


class SkillCreate(SkillBase):
    rubrics: list[SkillLevelRubricCreate] = Field(default_factory=list)


class SkillUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    display_id: str | None = None
    group_id: uuid.UUID | None = None
    domain: str | None = None
    sub_domain: str | None = None
    skill_family: str | None = None
    classification: str | None = None
    category: str | None = None
    description: str | None = None


class SkillRead(SkillBase):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    group_id: uuid.UUID | None = None
    group_name: str | None = None
    is_starred: bool = False
    created_at: datetime
    updated_at: datetime
    rubrics: list[SkillLevelRubricRead] = Field(default_factory=list)
    courses: list[SkillCourseRead] = Field(default_factory=list)


# --- Hierarchical Tree Schema ---

class SkillTreeGroup(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    description: str | None = None
    skills: list[SkillRead] = Field(default_factory=list)


# --- Class Skill Association Schemas ---

class SkillRubricGenerateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255, description="Display name of the skill")
    classification: str | None = None
    domain: str | None = None
    sub_domain: str | None = None
    skill_family: str | None = None
    description: str | None = None


class SkillRubricGenerateResponse(BaseModel):
    rubrics: list[SkillLevelRubricCreate]


class ClassSkillAssignPayload(BaseModel):
    skill_ids: list[uuid.UUID] = Field(min_length=1, description="List of skill IDs to assign to the class")


class SkillStarPayload(BaseModel):
    is_starred: bool | None = Field(default=None, description="Explicit star state, or null to toggle")


class SkillRecommendationRead(BaseModel):
    skill_id: uuid.UUID
    skill_code: str
    skill_name: str
    display_id: str | None = None
    domain: str | None = None
    sub_domain: str | None = None
    skill_family: str | None = None
    category: str
    description: str | None = None
    match_score: int | None = Field(default=None, description="Optional internal score")
    matched_document: str | None = None
    target_unit_number: int | None = None
    target_unit_title: str | None = None
    target_level: str = "BASIC"
    target_level_index: int = 1
    target_level_title: str = "Level 1: Basic"
    target_level_sub: str | None = None
    level_progression: str | None = None
    reason: str
    is_assigned: bool = False
    is_starred: bool = False


class ClassSkillRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    class_id: uuid.UUID
    skill_id: uuid.UUID
    created_at: datetime
    skill: SkillRead


# --- AI-205: student profile and class attainment reads ---

class AttainmentEvidenceRead(BaseModel):
    """Evidence shown only to the owner of the attainment.

    Score fields come from the stored attempt that earned the highest level;
    they are optional because an attempt can be deleted or never carry totals.
    """

    class_id: uuid.UUID | None = None
    class_code: str | None = None
    class_name: str | None = None
    quiz_title: str | None = None
    score: float | None = None
    max_score: float | None = None
    percentage: float | None = None


class StudentAchievementRead(BaseModel):
    skill_id: uuid.UUID
    code: str
    name: str
    group_name: str | None = None
    level: SkillLevel
    attained_at: datetime
    evidence: AttainmentEvidenceRead | None = None


class StudentAchievementsRead(BaseModel):
    skills: list[StudentAchievementRead] = Field(default_factory=list)


class StudentClassSkillRead(BaseModel):
    """A class skill with the student's accumulated level.

    ``status`` distinguishes never assessed from assessed-but-not-attained:
    - NOT_ASSESSED: no graded attempt has included this skill yet.
    - NOT_ATTAINED: at least one graded attempt included it, but no level passed.
    - ATTAINED: the persisted highest level (never recomputed on GET).
    """

    skill_id: uuid.UUID
    code: str
    name: str
    group_name: str | None = None
    description: str | None = None
    assessed: bool
    status: AttainmentStatus
    level: SkillLevel | None = None
    attained_at: datetime | None = None


class StudentClassSkillsRead(BaseModel):
    class_id: uuid.UUID
    class_code: str
    class_name: str
    semester: str
    academic_year: str
    skills: list[StudentClassSkillRead] = Field(default_factory=list)


class StudentClassSkillClassesRead(BaseModel):
    classes: list[StudentClassSkillsRead] = Field(default_factory=list)


class ClassMatrixSkillRead(BaseModel):
    skill_id: uuid.UUID
    code: str
    name: str
    group_name: str | None = None


class ClassMatrixStudentRead(BaseModel):
    student_id: uuid.UUID
    student_code: str | None = None
    full_name: str


class ClassMatrixCellRead(BaseModel):
    skill_id: uuid.UUID
    status: AttainmentStatus
    level: SkillLevel | None = None


class ClassMatrixRowRead(BaseModel):
    student_id: uuid.UUID
    levels: list[ClassMatrixCellRead] = Field(default_factory=list)


class ClassSkillMatrixRead(BaseModel):
    """Teacher view: global highest attained level per student/skill.

    Cells intentionally carry the level only — no attempt, source class or
    timestamp — so a trainer can never see evidence outside their own class.
    """

    class_id: uuid.UUID
    class_code: str
    class_name: str
    skills: list[ClassMatrixSkillRead] = Field(default_factory=list)
    students: list[ClassMatrixStudentRead] = Field(default_factory=list)
    rows: list[ClassMatrixRowRead] = Field(default_factory=list)
    page: int = 1
    page_size: int = 50
    total_students: int = 0
