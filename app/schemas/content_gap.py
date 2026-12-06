"""Pydantic schemas for Content Gap dashboard and reporting (AI-91, Phase 3)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class ContentGapQuestion(BaseModel):
    """An individual student inquiry that triggered web search fallback."""

    id: str = Field(..., description="Message UUID or query reference ID")
    question: str = Field(..., description="Actual student question text")
    timestamp: datetime = Field(..., description="When the inquiry was made")
    concept_tag: str | None = Field(default=None, description="Extracted key concept or subtopic")


class ContentGapReasonGroup(BaseModel):
    """Pedagogical grouping of student questions under a specific web fallback reason."""

    reason_type: Literal[
        "missing_code",
        "missing_comparison",
        "debugging_error",
        "missing_concept",
    ] = Field(..., description="System key for the pedagogical reason")
    title: str = Field(..., description="Human-readable reason title (e.g. Missing Practical Code Implementation)")
    explanation: str = Field(
        ...,
        description="Clear explanation of why lecture materials failed to answer and forced web search",
    )
    questions: list[ContentGapQuestion] = Field(
        default_factory=list,
        description="List of specific student questions belonging to this reason",
    )
    question_count: int = Field(default=0, description="Number of questions under this reason")


class QuestionPattern(BaseModel):
    """A synthesized recurring question theme summarizing multiple similar student questions."""

    pattern: str = Field(..., description="Synthesized question theme (e.g. Comparing C++ vs Python memory & performance)")
    inquiry_count: int = Field(default=1, description="Number of times this question was asked with web fallback")
    total_inquiry_count: int = Field(default=1, description="Total questions asked on this theme (material + web)")
    student_count: int = Field(default=1, description="Number of distinct students who asked it")
    pedagogical_category: str = Field(default="In-Scope Comparison", description="Category of difficulty")
    sample_question: str | None = Field(default=None, description="One representative student wording")
    suggested_action: str | None = Field(default=None, description="Actionable curriculum advice specific to this pattern")
    scope_type: str = Field(default="core_curriculum", description="Whether this is core_curriculum or enrichment")


class StudentWeaknessProfile(BaseModel):
    """Pedagogical analysis of student learning difficulties and conceptual misconceptions."""

    struggle_summary: str = Field(..., description="What concept or mechanism students are finding difficult")
    severity: Literal["high", "medium", "low"] = Field(default="high", description="Weakness severity")
    question_patterns: list[QuestionPattern] = Field(
        default_factory=list,
        description="Top recurring question themes (synthesized and deduplicated)",
    )


class CurriculumGapProfile(BaseModel):
    """Pedagogical analysis of missing coverage in lecture slides and actionable advice."""

    missing_points: list[str] = Field(
        default_factory=list,
        description="Specific topics/concepts missing in lecture slides",
    )
    recommendation: str = Field(
        ...,
        description="Actionable recommendation for teacher on what slide/material to add next",
    )


class ContentGapTopicReport(BaseModel):
    """Report and metrics for a single course category/topic."""

    category_id: str = Field(..., description="UUID string of the topic")
    category_name: str = Field(..., description="Name of the curriculum topic")
    parent_id: str | None = Field(default=None, description="Parent category UUID if this is a subtopic")
    material_answers: int = Field(default=0, description="Number of queries answered directly from lecture slides")
    web_fallbacks: int = Field(default=0, description="Total student inquiries requiring web search")
    dedup_web_fallbacks: int = Field(default=0, description="Deduplicated search count (max 1 per student per day)")
    total_queries: int = Field(default=0, description="Total inquiries in this topic")
    fallback_ratio: float = Field(default=0.0, description="Ratio of web search fallbacks (0.0 to 1.0)")
    distinct_students: int = Field(default=0, description="Count of distinct students who searched this topic")
    class_percentage: float = Field(default=0.0, description="Percentage of class affected (0.0 to 100.0)")
    status: Literal["critical", "warning", "good"] = Field(
        ...,
        description="'critical' = Needs Materials, 'warning' = Moderate, 'good' = Well Covered",
    )
    student_weakness: StudentWeaknessProfile = Field(
        ...,
        description="Insights on student knowledge weaknesses and synthesized question themes",
    )
    curriculum_gap: CurriculumGapProfile = Field(
        ...,
        description="Insights on missing lecture materials and teacher action recommendations",
    )
    reason_groups: list[ContentGapReasonGroup] = Field(
        default_factory=list,
        description="Detailed reason groups kept for drilldown",
    )


class ContentGapUnitMetric(BaseModel):
    """Per-unit inquiry breakdown for the Content Gap unit coverage bar chart."""

    unit_number: int | None = Field(
        default=None, description="Syllabus unit number; null for unattributed/general inquiries"
    )
    unit_label: str = Field(..., description="Short unit label (e.g. 'Unit 1' or 'General')")
    unit_title: str = Field(..., description="Full unit title from the class syllabus")
    material_answers: int = Field(default=0, description="Queries answered from uploaded course materials")
    web_fallbacks: int = Field(default=0, description="Queries that required external web search")
    total_queries: int = Field(default=0, description="Total queries attributed to this unit")


class GapTicketRef(BaseModel):
    """Lightweight reference to an active ticket grouped inside a consolidated gap topic."""

    id: str = Field(..., description="Ticket UUID")
    question: str = Field(..., description="Student ticket question")
    student_name: str = Field(default="Student", description="Student display name")
    status: str = Field(default="OPEN", description="Current ticket status")


class SynthesizedGapIssue(BaseModel):
    """A distilled, English-normalized content gap issue from active tickets or web fallbacks."""

    id: str = Field(..., description="Primary ticket UUID or web-cluster identifier")
    source: Literal["ticket", "web_search"] = Field(
        ..., description="Whether this issue originates from active student tickets or web search telemetry"
    )
    issue_title: str = Field(
        ..., description="Concise, synthesized English title summarizing the core learning/material gap"
    )
    sample_question: str | None = Field(
        default=None, description="Representative raw student inquiry for reference"
    )
    sample_questions: list[str] = Field(
        default_factory=list,
        description="Up to 6 unique representative student inquiries consolidated in this topic",
    )
    unit_number: int | None = Field(default=None, description="Matched syllabus unit number, if any")
    unit_label: str = Field(..., description="Short unit badge label (e.g. 'Unit 2' or 'General')")
    unit_title: str | None = Field(default=None, description="Full title of the matched syllabus unit")
    category_key: Literal[
        "materials",
        "exercises",
        "theory",
        "debugging",
        "telemetry",
        "enrichment",
        "others",
    ] = Field(..., description="Standardized issue category key")
    category_label: str = Field(..., description="Human-readable category label")
    priority: Literal["High", "Medium", "Low", "Info"] = Field(..., description="Action priority")
    priority_reason: str = Field(..., description="Explanation of how priority was determined")
    proposed_resolution: str = Field(
        ..., description="Concrete, tailored actionable English recommendation for the instructor"
    )
    resolution_steps: list[str] = Field(
        default_factory=list,
        description="Structured per-angle action bullets covering each distinct need in a consolidated topic",
    )
    ticket_count: int = Field(default=0, description="Count of active tickets clustered in this issue")
    web_query_count: int = Field(default=0, description="Count of web-fallback queries in this issue")
    student_count: int = Field(default=1, description="Distinct students represented in this issue")
    ticket_ids: list[str] = Field(
        default_factory=list, description="Active ticket UUIDs belonging to this cluster"
    )
    ticket_items: list[GapTicketRef] = Field(
        default_factory=list,
        description="Detailed active tickets grouped inside this consolidated topic for drill-down",
    )


class ContentGapDashboardResponse(BaseModel):
    """Complete dashboard response for Content Gap Overview and Modal dialog."""

    class_id: uuid.UUID = Field(..., description="Target class UUID")
    window_days: int = Field(default=30, description="Lookback window in days (e.g. 7, 30, 90)")
    total_web_fallbacks: int = Field(default=0, description="Total queries answered via external web search")
    total_material_answers: int = Field(default=0, description="Total queries answered from class documents")
    overall_coverage_rate: float = Field(default=100.0, description="Percentage answered from materials")
    critical_topics_count: int = Field(default=0, description="Count of topics marked as Needs Materials")
    total_students_enrolled: int = Field(default=0, description="Active students in the class")
    topics: list[ContentGapTopicReport] = Field(
        default_factory=list,
        description="All analyzed course topics sorted by deficit severity",
    )
    unit_metrics: list[ContentGapUnitMetric] = Field(
        default_factory=list,
        description="Per-unit coverage and web-fallback telemetry derived from the class syllabus",
    )
    issues: list[SynthesizedGapIssue] = Field(
        default_factory=list,
        description="Synthesized English gap issues from active tickets and web search fallbacks",
    )
    has_real_data: bool = Field(
        default=False,
        description="True when the class has at least one real chat turn or active ticket",
    )
    last_updated_at: datetime = Field(..., description="Timestamp of when analytics were computed")


class ContentGapDigestUnit(BaseModel):
    """One syllabus unit's aggregate for a digest window (AI-196).

    Counts only: no question text and no student identity is ever included.
    """

    unit_number: int | None = Field(
        default=None, description="Syllabus unit number; null when the class has no roadmap"
    )
    unit_title: str = Field(..., description="Unit title from the syllabus roadmap")
    question_count: int = Field(default=0, description="Questions asked in this window")
    distinct_students: int = Field(default=0, description="Distinct students who asked")
    web_fallback_count: int = Field(
        default=0, description="Questions that needed a web search fallback"
    )
    previous_question_count: int = Field(
        default=0, description="Questions asked in the comparison window"
    )
    previous_distinct_students: int = Field(
        default=0, description="Distinct students in the comparison window"
    )
    question_delta: int = Field(default=0, description="question_count - previous_question_count")
    student_delta: int = Field(default=0, description="distinct_students - previous_distinct_students")


class ContentGapDigestResponse(BaseModel):
    """A weekly Content Gap digest grouped by syllabus unit (AI-196).

    Separate from :class:`ContentGapDashboardResponse`, which is the 30-day
    live view. This is a stored snapshot of a shorter, configurable window.
    """

    class_id: uuid.UUID = Field(..., description="Target class UUID")
    window_days: int = Field(..., description="Configured window length in days")
    window_start: datetime = Field(..., description="Inclusive start of the window")
    window_end: datetime = Field(..., description="Exclusive end of the window")
    previous_window_start: datetime = Field(
        ..., description="Inclusive start of the comparison window"
    )
    previous_window_end: datetime = Field(
        ..., description="Exclusive end of the comparison window"
    )
    total_questions: int = Field(default=0, description="Questions across all units")
    total_distinct_students: int = Field(default=0, description="Distinct students across all units")
    total_question_delta: int = Field(
        default=0, description="Total questions minus the previous window's total"
    )
    units: list[ContentGapDigestUnit] = Field(
        default_factory=list, description="Per-unit aggregates, largest question count first"
    )
    generated_at: datetime = Field(..., description="When this snapshot was generated")
