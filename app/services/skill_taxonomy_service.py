"""Skill taxonomy normalizer and assessment evaluation services."""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.models.quiz import SKILL_LEVELS

logger = logging.getLogger(__name__)

# Bảng ánh xạ ký tự đặc biệt phổ biến trong lập trình
SPECIAL_CHAR_MAP = {
    "+": "_PLUS_",
    "#": "_SHARP_",
    "&": "_AND_",
    ".": "_DOT_",
    "-": "_",
    "/": "_",
    "\\": "_",
}

LEVEL_NORMALIZATION = {
    "NOVICE": "NO_EXPERIENCE",
    "REMEMBER": "NO_EXPERIENCE",
    "NO_EXPERIENCE": "NO_EXPERIENCE",
    "BEGINNER": "BASIC",
    "UNDERSTAND": "BASIC",
    "BASIC": "BASIC",
    "COMPETENT": "INTERMEDIATE",
    "APPLY": "INTERMEDIATE",
    "INTERMEDIATE": "INTERMEDIATE",
    "PROFICIENT": "ADVANCED",
    "ANALYZE": "ADVANCED",
    "ADVANCED": "ADVANCED",
    "MASTER": "EXPERT",
    "EXPERT": "EXPERT",
}

DEFAULT_THRESHOLDS: dict[str, int] = {
    "NO_EXPERIENCE": 80,
    "BASIC": 75,
    "INTERMEDIATE": 70,
    "ADVANCED": 65,
    "EXPERT": 60,
    # Backward compatibility
    "NOVICE": 80,
    "BEGINNER": 75,
    "COMPETENT": 70,
    "PROFICIENT": 65,
    "MASTER": 60,
}

DEFAULT_ANOMALY_THRESHOLD = 80
# One graded question per (skill, difficulty) cell is enough to score that cell.
# The quiz blueprint spreads a fixed total across every skill x tier, so cells
# routinely hold 1-2 questions; a threshold of 3 marked them all
# INSUFFICIENT_DATA and no student ever attained a skill.
DEFAULT_MIN_SAMPLE_SIZE = 1


def normalize_skill_code(val: str | None) -> str:
    """Normalize skill name into an uppercase snake_case identifier code."""
    if not val or not val.strip():
        raise ValueError("Skill code không được để trống.")

    s = val.strip()
    # 1. Xử lý đ/Đ tiếng Việt mà NFKD không phân rã được
    s = s.replace("đ", "d").replace("Đ", "D")

    # 2. Xử lý trường hợp đặc biệt dấu chấm ở đầu (ví dụ: .NET -> DOT_NET)
    if s.startswith("."):
        s = "DOT_" + s[1:]

    # 3. Ánh xạ các ký tự đặc biệt
    for char, replacement in SPECIAL_CHAR_MAP.items():
        s = s.replace(char, replacement)

    # 4. NFKD Unicode và bỏ dấu
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")

    # 5. Kiểm tra ký tự lạ không thuộc bảng ánh xạ trước khi xóa (cho phép khoảng trắng)
    unsupported_chars = set(re.findall(r"[^a-zA-Z0-9_\s]", s))
    if unsupported_chars:
        raise ValueError(f"Skill name chứa các ký tự không được hỗ trợ: {unsupported_chars}")

    # 6. Thay thế khoảng trắng và ký tự lạ còn lại thành gạch dưới và viết hoa
    s = re.sub(r"[^a-zA-Z0-9]+", "_", s).strip("_").upper()
    s = re.sub(r"_+", "_", s)  # Gộp nhiều gạch dưới liên tiếp

    if not s:
        raise ValueError(f"Skill code '{val}' không hợp lệ sau khi chuẩn hóa.")

    if len(s) > 100:
        raise ValueError(f"Skill code '{s}' vượt quá độ dài tối đa 100 ký tự. Vui lòng rút gọn tên kỹ năng.")

    return s


def is_level_passed(earned_pts: Decimal, max_pts: Decimal, theta_pct: int) -> bool:
    """Exact decimal evaluation without float rounding errors."""
    if max_pts <= Decimal(0):
        return False
    return (earned_pts * Decimal(100)) >= (Decimal(theta_pct) * max_pts)


def evaluate_skill_taxonomy(
    items_by_skill: dict[str, dict[str, Any]],
    thresholds: dict[str, int] | None = None,
    anomaly_threshold: int = DEFAULT_ANOMALY_THRESHOLD,
    min_sample_size: int = DEFAULT_MIN_SAMPLE_SIZE,
) -> dict[str, Any]:
    """Evaluate skill taxonomy for a set of student answers grouped by skill.

    items_by_skill: {
        skill_code: {
            "skill_id": UUID,
            "skill_name": str,
            "answers": [
                {"difficulty": "NOVICE", "earned_pts": Decimal, "max_pts": Decimal},
                ...
            ]
        }
    }
    """
    cfg_thresholds = dict(thresholds or DEFAULT_THRESHOLDS)
    levels = list(SKILL_LEVELS)  # ["NO_EXPERIENCE", "BASIC", "INTERMEDIATE", "ADVANCED", "EXPERT"]
    report_skills: dict[str, Any] = {}

    for skill_code, skill_data in items_by_skill.items():
        skill_id = str(skill_data.get("skill_id", ""))
        skill_name = skill_data.get("skill_name", skill_code)
        answers = skill_data.get("answers", [])

        # 1. Tổng hợp dữ liệu từng bậc
        breakdown: dict[str, dict[str, Any]] = {}
        counts: dict[str, int] = {lvl: 0 for lvl in levels}
        earned_map: dict[str, Decimal] = {lvl: Decimal(0) for lvl in levels}
        max_map: dict[str, Decimal] = {lvl: Decimal(0) for lvl in levels}

        for ans in answers:
            raw_lvl = ans.get("difficulty", "NO_EXPERIENCE")
            lvl = LEVEL_NORMALIZATION.get(str(raw_lvl).upper(), str(raw_lvl).upper())
            if lvl in levels:
                counts[lvl] += 1
                earned_map[lvl] += Decimal(str(ans.get("earned_pts", 0)))
                max_map[lvl] += Decimal(str(ans.get("max_pts", 0)))

        # Xác định bậc trần đề thi (bậc cao nhất có câu hỏi)
        ceiling_level = None
        for lvl in reversed(levels):
            if counts[lvl] > 0:
                ceiling_level = lvl
                break

        for lvl in levels:
            c = counts[lvl]
            e = earned_map[lvl]
            m = max_map[lvl]
            theta = cfg_thresholds.get(lvl, 70)

            if c == 0:
                status = "NO_DATA"
                passed = False
                rate = None
            elif c < min_sample_size:
                status = "INSUFFICIENT_DATA"
                passed = is_level_passed(e, m, theta)
                rate = float(round((e / m) * Decimal(100), 2)) if m > 0 else 0.0
            else:
                status = "VALID"
                passed = is_level_passed(e, m, theta)
                rate = float(round((e / m) * Decimal(100), 2)) if m > 0 else 0.0

            breakdown[lvl] = {
                "count": c,
                "earned": float(round(e, 2)),
                "max": float(round(m, 2)),
                "rate": rate,
                "passed": passed,
                "threshold": theta,
                "status": status,
            }

        # 2. Duyệt Cổng Năng Lực (Gating Step)
        achieved_level = "NONE"
        reason = None
        blocked_at = None
        provisional = False
        ceiling_reached = False

        first_lvl = levels[0]
        first_stat = breakdown[first_lvl]["status"]
        if first_stat == "NO_DATA":
            reason = "NO_DATA"
        elif first_stat == "INSUFFICIENT_DATA":
            reason = "INSUFFICIENT_DATA"
            provisional = True
        elif not breakdown[first_lvl]["passed"]:
            reason = f"BELOW_{first_lvl}_THRESHOLD"
            blocked_at = first_lvl
        else:
            achieved_level = first_lvl
            for i in range(1, len(levels)):
                lvl = levels[i]
                stat = breakdown[lvl]["status"]
                if stat == "NO_DATA":
                    break
                if stat == "INSUFFICIENT_DATA":
                    provisional = True
                    break
                if breakdown[lvl]["passed"]:
                    achieved_level = lvl
                else:
                    blocked_at = lvl
                    break

        # Kiểm tra Chạm Trần Đề Thi
        if ceiling_level and achieved_level == ceiling_level:
            ceiling_reached = True
            provisional = False

        # 3. Phát hiện Bất thường & Lỗ hổng
        has_foundation_gap = False
        is_anomaly = False

        if blocked_at is not None:
            blocked_idx = levels.index(blocked_at)
            for j in range(blocked_idx + 1, len(levels)):
                higher_lvl = levels[j]
                h_b = breakdown[higher_lvl]
                # has_foundation_gap kích hoạt khi đạt ngưỡng thông thường
                if h_b["passed"]:
                    has_foundation_gap = True
                    # is_anomaly đòi hỏi mẫu VALID và đạt ngưỡng anomaly nghiêm ngặt (>= 80%)
                    eff_anomaly_theta = max(h_b["threshold"], anomaly_threshold)
                    if h_b["status"] == "VALID" and is_level_passed(
                        earned_map[higher_lvl], max_map[higher_lvl], eff_anomaly_theta
                    ):
                        is_anomaly = True

        # Invariant check
        assert not is_anomaly or has_foundation_gap, "Invariant violated: is_anomaly must imply has_foundation_gap"

        # 4. Tính toán Chỉ số Radar (Proficiency Index)
        base_score = 0.0 if achieved_level == "NONE" else float((levels.index(achieved_level) + 1) * 20)
        bonus = 0.0

        if achieved_level != levels[-1]:
            next_idx = 0 if achieved_level == "NONE" else levels.index(achieved_level) + 1
            if next_idx < len(levels):
                next_lvl = levels[next_idx]
                next_stat = breakdown[next_lvl]["status"]
                if next_stat == "VALID":
                    r_next = breakdown[next_lvl]["rate"] or 0.0
                    theta_next = cfg_thresholds.get(next_lvl, 70)
                    bonus = min(r_next, float(theta_next)) * (20.0 / float(theta_next))

        radar_value = round(min(100.0, base_score + bonus), 2)

        report_skills[skill_code] = {
            "skill_id": skill_id,
            "skill_code": skill_code,
            "skill_name": skill_name,
            "achieved_level": achieved_level,
            "reason": reason,
            "blocked_at": blocked_at,
            "ceiling_level": ceiling_level,
            "ceiling_reached": ceiling_reached,
            "provisional": provisional,
            "radar_value": radar_value,
            "has_foundation_gap": has_foundation_gap,
            "is_anomaly": is_anomaly,
            "level_breakdown": breakdown,
        }

    return {
        "version": "1.4.1",
        "config": {
            "thresholds": cfg_thresholds,
            "anomaly_threshold": anomaly_threshold,
            "min_sample_size": min_sample_size,
        },
        "skills": report_skills,
    }


def generate_draft_rubrics(
    name: str,
    classification: str | None = None,
    domain: str | None = None,
    sub_domain: str | None = None,
    skill_family: str | None = None,
    description: str | None = None,
) -> list[dict[str, Any]]:
    """Generate 5-level Dreyfus rubric criteria for a skill (AI or contextual heuristics)."""
    try:
        import json

        from langchain_core.messages import HumanMessage, SystemMessage

        from app.services.llm.provider import get_llm_model

        llm = get_llm_model()
        sys_msg = SystemMessage(
            content=(
                "You are an expert curriculum architect and technical evaluator. "
                "Your objective is to generate highly specific, pedagogically rigorous 5-level Dreyfus rubrics "
                "tailored directly to the provided skill, incorporating the exact technical keywords, concepts, "
                "tools, and principles described in the prompt. Avoid generic boilerplate descriptions.\n\n"
                "The 5 canonical levels MUST be strictly labeled as:\n"
                "1. NO_EXPERIENCE: Fixed canonical standard. The description MUST be exactly: 'The individual with no experience or no understanding to perform the task.'\n"
                "2. BASIC: Grasps fundamental syntax and basic concepts, can follow guided tutorials or boilerplate under supervision.\n"
                "3. INTERMEDIATE: Working competency, can independently build standard implementations and troubleshoot common issues.\n"
                "4. ADVANCED: In-depth practical mastery, designs robust architectures, optimizes performance, handles complex edge cases, and mentors.\n"
                "5. EXPERT: Authoritative mastery, defines industry or systemic standards, solves critical complex failures, pioneers new patterns.\n\n"
                "Return STRICTLY a JSON object with a single key 'rubrics' containing a list of 5 objects:\n"
                "- 'level': Exactly one of ['NO_EXPERIENCE', 'BASIC', 'INTERMEDIATE', 'ADVANCED', 'EXPERT']\n"
                "- 'description': Highly specific, articulate 2-3 sentence assessment criteria describing what the learner can/cannot do using the specific keywords, technologies, and concepts of this skill.\n"
                "- 'threshold_pct': Integer [80 for NO_EXPERIENCE, 75 for BASIC, 70 for INTERMEDIATE, 65 for ADVANCED, 60 for EXPERT]"
            )
        )
        user_prompt = (
            f"Competency/Skill Name: {name}\n"
            f"Classification: {classification or 'Technical Skill'}\n"
            f"Domain: {domain or 'N/A'}\n"
            f"Sub-domain: {sub_domain or 'N/A'}\n"
            f"Skill Family: {skill_family or 'N/A'}\n"
            f"Skill Context & Required Keywords: {description or 'N/A'}\n\n"
            "Generate specific, context-rich Dreyfus rubric JSON:"
        )
        res = llm.invoke([sys_msg, HumanMessage(content=user_prompt)])
        content = res.content
        extracted_text = ""
        if isinstance(content, str):
            extracted_text = content
        elif isinstance(content, list):
            extracted_text = "".join(
                p.get("text", "") if isinstance(p, dict) else str(p) for p in content
            )
        else:
            extracted_text = str(content)

        match = re.search(r"\{[\s\S]*\}", extracted_text)
        if match:
            data = json.loads(match.group(0))
            raw_list = data.get("rubrics", [])
            if len(raw_list) == 5:
                canonical_order = ["NO_EXPERIENCE", "BASIC", "INTERMEDIATE", "ADVANCED", "EXPERT"]
                threshold_defaults = {
                    "NO_EXPERIENCE": 80,
                    "BASIC": 75,
                    "INTERMEDIATE": 70,
                    "ADVANCED": 65,
                    "EXPERT": 60,
                }
                normalized_rubrics = []
                for idx, r in enumerate(raw_list):
                    raw_lvl = str(r.get("level", "")).upper().replace(" ", "_")
                    norm_lvl = LEVEL_NORMALIZATION.get(
                        raw_lvl, canonical_order[idx] if idx < len(canonical_order) else "INTERMEDIATE"
                    )
                    pct = r.get("threshold_pct") or threshold_defaults.get(norm_lvl, 70)
                    if norm_lvl == "NO_EXPERIENCE":
                        desc_val = "The individual with no experience or no understanding to perform the task."
                        pct = 80
                    else:
                        desc_val = str(r.get("description", "")).strip()
                    normalized_rubrics.append(
                        {
                            "level": norm_lvl,
                            "description": desc_val,
                            "threshold_pct": int(pct),
                        }
                    )
                return normalized_rubrics
    except Exception as exc:  # noqa: BLE001
        logger.debug("Rubric AI generation fallback to heuristic: %s", exc)

    # Contextual heuristic templates fallback
    c_lower = (classification or "").lower()
    is_tool = "tool" in c_lower
    is_soft = "soft" in c_lower
    clean_name = name.strip()

    if is_tool:
        return [
            {
                "level": "NO_EXPERIENCE",
                "description": "The individual with no experience or no understanding to perform the task.",
                "threshold_pct": 80,
            },
            {
                "level": "BASIC",
                "description": f"Understands the fundamental setup and basic command/interface of {clean_name}. Can carry out simple guided operations and use standard configurations with step-by-step assistance.",
                "threshold_pct": 75,
            },
            {
                "level": "INTERMEDIATE",
                "description": f"Regularly and independently applies {clean_name} to day-to-day development or operational workflows. Effectively resolves routine tool errors and executes typical configurations.",
                "threshold_pct": 70,
            },
            {
                "level": "ADVANCED",
                "description": f"Exhibits deep expertise in configuring, customizing, and automating {clean_name}. Capable of diagnosing complex operational anomalies, optimizing performance, and setting tool standards.",
                "threshold_pct": 65,
            },
            {
                "level": "EXPERT",
                "description": f"Authoritative expert and technical lead for {clean_name}. Architects organization-wide deployment strategies, builds custom extensions, and guides best practices across teams.",
                "threshold_pct": 60,
            },
        ]
    elif is_soft:
        return [
            {
                "level": "NO_EXPERIENCE",
                "description": "The individual with no experience or no understanding to perform the task.",
                "threshold_pct": 80,
            },
            {
                "level": "BASIC",
                "description": f"Demonstrates basic awareness of {clean_name}. Able to apply fundamental interpersonal techniques in familiar, low-pressure situations with ongoing guidance.",
                "threshold_pct": 75,
            },
            {
                "level": "INTERMEDIATE",
                "description": f"Consistently and independently demonstrates {clean_name} across daily collaborative environments, navigating common team challenges and cross-functional communication.",
                "threshold_pct": 70,
            },
            {
                "level": "ADVANCED",
                "description": f"Models exemplary {clean_name} under complex, ambiguous, or high-stakes conditions. Actively mentors colleagues and facilitates productive resolution of challenging dynamics.",
                "threshold_pct": 65,
            },
            {
                "level": "EXPERT",
                "description": f"Recognized organizational champion in {clean_name}. Shapes team culture, develops behavioral standards, and influences organizational leadership effectively.",
                "threshold_pct": 60,
            },
        ]
    else:
        return [
            {
                "level": "NO_EXPERIENCE",
                "description": "The individual with no experience or no understanding to perform the task.",
                "threshold_pct": 80,
            },
            {
                "level": "BASIC",
                "description": f"Understands the foundational purpose, core syntax, and basic use cases of {clean_name}. Can perform simple guided tasks and standard boilerplate code with supervisor guidance.",
                "threshold_pct": 75,
            },
            {
                "level": "INTERMEDIATE",
                "description": f"Demonstrates a working understanding of {clean_name}. Able to independently build standard implementations, debug typical issues, and integrate components into broader solutions.",
                "threshold_pct": 70,
            },
            {
                "level": "ADVANCED",
                "description": f"Exhibits deep practical and theoretical mastery of {clean_name}. Capable of designing complex modules, optimizing execution and resource usage, and handling critical edge cases.",
                "threshold_pct": 65,
            },
            {
                "level": "EXPERT",
                "description": f"Mastery of {clean_name} with near-flawless architectural insight. Establishes standards, drives innovative production designs, and mentors senior practitioners.",
                "threshold_pct": 60,
            },
        ]


@dataclass
class EvaluatedSkillProficiency:
    level_key: str  # 'BASIC' | 'INTERMEDIATE' | 'ADVANCED'
    level_index: int  # 1 | 2 | 3
    level_badge: str  # 'Level 1' | 'Level 2' | 'Level 3'
    level_title: str  # 'Level 1: Basic' | 'Level 2: Intermediate' | 'Level 3: Advanced'
    level_sub: str  # Pedagogical competency focus
    reason: str  # Explanation of why this level was assessed


def evaluate_skill_proficiency(
    course_code: str,
    course_name: str,
    unit_number: int,
    unit_title: str,
    unit_description: str | None,
    unit_content: str | None,
    skill_name: str,
    skill_code: str,
) -> EvaluatedSkillProficiency:
    """Realistic pedagogical evaluation of skill proficiency level for a syllabus unit.

    Aligns Bloom's cognitive depth and course academic level with Dreyfus ladder:
    - 100-level courses (introductory): Capped at Level 2 (Intermediate).
    - 200/300-level courses (intermediate/advanced): Capped at Level 3 (Advanced).
    - Level 4 (Expert): Never awarded by individual semester courses; represents years of industry mastery.
    """
    full_course = f"{course_code} {course_name}".lower()
    match = re.search(r"\b(\d{3})\b", course_code)
    code_num = int(match.group(1)) if match else 101

    is_intro = code_num < 200 or any(
        k in full_course for k in ["intro", "introduction", "fundamental", "basic", "concept"]
    )
    is_advanced = code_num >= 300 or any(
        k in full_course for k in ["advanced", "expert", "master", "fintech"]
    )

    # Academic course ceiling
    course_ceiling = 2 if is_intro else (3 if is_advanced else 2)

    desc_lower = (unit_description or "").lower()
    title_lower = unit_title.lower()
    content_lower = (unit_content or "").lower()
    combined_unit_text = f"{title_lower} {desc_lower} {content_lower}"

    l1_desc_keywords = [
        "simple", "basic", "syntax", "types", "expressions", "console i/o",
        "cin/cout", "branching", "iteration", "loops", "reusable functions",
        "install", "setup", "overview", "theory", "guided", "intro",
    ]
    l2_desc_keywords = [
        "implement", "classes", "class", "oop", "inheritance", "polymorphism",
        "encapsulation", "pointers", "references", "dynamic memory", "data structures",
        "collections", "stl", "mini project", "project", "console application",
        "hands-on", "debug", "debugging", "valgrind", "gdb", "test and debug",
        "unit testing", "fastapi", "dataframe",
    ]
    l3_desc_keywords = [
        "architect", "architecture", "optimize", "optimization", "distributed",
        "concurrency", "multithreading", "high-performance", "production", "scalable",
        "security audit", "deep learning pipeline",
    ]

    # Toolchain setup / basic build skills in Unit 1 default to Level 1
    if skill_code in ["CPP_CMAKE", "DEVOPS_GIT"] and unit_number == 1:
        raw_level = 1
        level_rationale = "Foundational toolchain setup & compiler execution."
    elif any(k in desc_lower for k in l3_desc_keywords) and not is_intro:
        raw_level = 3
        level_rationale = "Advanced system architecture, concurrency, or performance optimization."
    elif any(k in desc_lower for k in l2_desc_keywords):
        raw_level = 2
        level_rationale = "Working knowledge: Practical coding, OOP implementation, or debugging."
    elif any(k in title_lower for k in ["oop", "structures", "project", "practice", "application"]):
        raw_level = 2
        level_rationale = "Applied practical project and data structures."
    elif any(k in desc_lower for k in l1_desc_keywords) or unit_number == 1:
        raw_level = 1
        level_rationale = "Foundational syntax recognition, basic definitions, and guided problem-solving."
    elif any(k in combined_unit_text for k in l2_desc_keywords):
        raw_level = 2
        level_rationale = "Working knowledge: Standard templates and guided problem-solving."
    else:
        raw_level = 1
        level_rationale = "Foundational concepts and guided steps."

    final_idx = max(1, min(course_ceiling, raw_level))
    level_map = {
        1: ("BASIC", "Level 1", "Level 1: Basic", "Foundational Syntax & Recall"),
        2: ("INTERMEDIATE", "Level 2", "Level 2: Intermediate", "Working Knowledge & Practical Implementation"),
        3: ("ADVANCED", "Level 3", "Level 3: Advanced", "Independent System Architecture & Optimization"),
    }
    key, badge, title, sub = level_map[final_idx]

    return EvaluatedSkillProficiency(
        level_key=key,
        level_index=final_idx,
        level_badge=badge,
        level_title=title,
        level_sub=sub,
        reason=level_rationale,
    )
