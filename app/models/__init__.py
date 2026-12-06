"""SQLAlchemy models - source of truth for the ERD (AI-119 aligns here)."""

from app.models.attendance import (  # noqa: F401
    Attendance,
    ClassSchedule,
    ClassSession,
    Holiday,
    LeaveRequest,
    TicketHandover,
    TrainerDayStatus,
)
from app.models.category import ClassCategory  # noqa: F401
from app.models.chat import ChatMessage, ChatSession, ChatWebConsent  # noqa: F401
from app.models.content_gap_cache import ContentGapDashboardCache  # noqa: F401
from app.models.content_gap_digest import ContentGapDigest  # noqa: F401
from app.models.course import Class, ClassConfig, ClassTrainer, Course, Enrollment  # noqa: F401
from app.models.document import Document, SyllabusUnit  # noqa: F401
from app.models.email_outbox import EmailOutbox  # noqa: F401
from app.models.gemini_key import GeminiApiKey, GeminiKeyModelCooldown  # noqa: F401
from app.models.import_job import ImportBatch, ImportRow  # noqa: F401
from app.models.question_bank import BankQuestion, BankQuestionOption  # noqa: F401
from app.models.quiz import (  # noqa: F401
    Quiz,
    QuizAnswer,
    QuizAttempt,
    QuizOption,
    QuizQuestion,
)
from app.models.skill import (  # noqa: F401
    ClassSkill,
    Skill,
    SkillGroup,
    SkillLevelRubric,
    StudentSkillAttainment,
)
from app.models.system_config import SystemConfig  # noqa: F401
from app.models.ticket import Ticket, TicketAttachment, TicketReply  # noqa: F401
from app.models.usage import ChatDailyUsage  # noqa: F401
from app.models.user import Account, Permission, Role, RolePermission, User  # noqa: F401
