"""Request and response schemas for student-initiated tickets (AI-81)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

TicketStatus = Literal["OPEN", "ANSWERED", "RESOLVED", "EXPIRED"]


class TicketCreate(BaseModel):
    class_id: uuid.UUID
    question: str = Field(min_length=1, max_length=10000)
    original_question: str | None = Field(default=None, max_length=10000)
    agent_answer: str | None = Field(default=None, max_length=10000)
    details: str | None = Field(default=None, max_length=10000)
    category: str | None = Field(default=None, max_length=100)

    @field_validator("question")
    @classmethod
    def normalize_question(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Question must not be empty.")
        return cleaned

    @field_validator("details", "agent_answer", "original_question")
    @classmethod
    def normalize_details(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


class TicketReplyCreate(BaseModel):
    message: str = Field(default="", max_length=10000)
    # Uploaded first via POST /api/tickets/{id}/attachments, then bound here.
    attachment_ids: list[uuid.UUID] = Field(default_factory=list, max_length=3)

    @field_validator("message")
    @classmethod
    def normalize_message(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def require_body(self) -> TicketReplyCreate:
        if not self.message and not self.attachment_ids:
            raise ValueError("Message must not be empty.")
        return self


class TicketAttachmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ticket_id: uuid.UUID
    reply_id: uuid.UUID | None = None
    kind: Literal["IMAGE", "EMOJI"]
    file_name: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None
    emoji: str | None = None
    created_at: datetime


class TicketReplyRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ticket_id: uuid.UUID
    user_id: uuid.UUID
    # Display name of whoever wrote the reply, so a thread can show a TA or an
    # administrator instead of assuming the ticket owner answered.
    author_name: str | None = None
    message: str
    created_at: datetime
    attachments: list[TicketAttachmentRead] = Field(default_factory=list)


class TicketRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    class_id: uuid.UUID
    student_id: uuid.UUID
    question: str
    original_question: str | None = None
    agent_answer: str | None = None
    category: str | None = None
    citations: list[dict[str, Any]] = Field(default_factory=list)
    source_message_id: uuid.UUID | None = None
    status: TicketStatus
    created_at: datetime
    escalated_to_id: uuid.UUID | None = None
    escalated_at: datetime | None = None
    escalated_to_name: str | None = None
    student_seen_at: datetime | None = None
    owner_trainer_id: uuid.UUID | None = None
    owner_trainer_name: str | None = None
    queued_for_admin_at: datetime | None = None
    handover_from_id: uuid.UUID | None = None
    handover_from_name: str | None = None
    handover_reason: str | None = None
    handover_at: datetime | None = None


class TicketThreadRead(TicketRead):
    replies: list[TicketReplyRead] = Field(default_factory=list)


class TicketInboxItem(TicketRead):
    student_name: str
    class_name: str
    class_code: str
    class_status: str = "ACTIVE"
    replies: list[TicketReplyRead] = Field(default_factory=list)


class TicketListResponse(BaseModel):
    items: list[TicketInboxItem]
    total: int
    page: int
    page_size: int


class TicketClassCounts(BaseModel):
    """Open/completed totals for one class (AI-89 AC-03)."""

    class_id: uuid.UUID
    class_code: str
    class_name: str
    class_status: str = "ACTIVE"
    open_count: int
    completed_count: int
    expired_count: int


class TicketCountsResponse(BaseModel):
    items: list[TicketClassCounts]
    open_total: int
    completed_total: int
