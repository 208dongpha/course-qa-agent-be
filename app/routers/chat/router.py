"""Class-scoped SSE chat endpoint (AI-61)."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from sqlalchemy.orm import Session

from app.core import word_limit
from app.core.deps import get_current_user, get_db
from app.models.course import Class, ClassTrainer, Enrollment
from app.models.document import Document
from app.models.ticket import Ticket
from app.models.user import User
from app.schemas.chat import (
    ChatQuotaResponse,
    ChatRequest,
    WebConsentDecisionRequest,
    WebConsentPendingResponse,
    WebConsentResult,
)
from app.schemas.tickets import TicketRead
from app.services import (
    chat_context_service,
    document_service,
    pdf_highlight_service,
    quota_service,
    strict_chat_service,
    strict_web_service,
    web_consent_service,
)
from app.services.course_service import STATUS_ARCHIVED

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/chat", tags=["chat"])


class AnswerFeedback(BaseModel):
    feedback: Literal["helpful", "not_helpful"]


class ConfirmAnswerTicket(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: StrictBool
    details: str | None = Field(default=None, max_length=10000)
    category: str | None = Field(default=None, max_length=100)

    @field_validator("confirmed")
    @classmethod
    def require_confirmation(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Explicit confirmation is required.")
        return value


@router.post("/messages/{message_id}/ticket", response_model=TicketRead, status_code=201)
def confirm_answer_ticket(
    message_id: uuid.UUID,
    payload: ConfirmAnswerTicket,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Ticket:
    from app.services.answer_feedback_service import create_answer_ticket

    ticket, created = create_answer_ticket(
        db,
        current_user,
        message_id,
        (payload.details or "").strip() or None,
        category=payload.category,
    )
    response.status_code = 201 if created else 200
    return ticket


@router.put("/messages/{message_id}/feedback", response_model=AnswerFeedback)
def update_answer_feedback(
    message_id: uuid.UUID,
    payload: AnswerFeedback,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AnswerFeedback:
    from app.services.answer_feedback_service import owned_answer

    message = owned_answer(db, current_user, message_id)
    message.feedback = payload.feedback
    db.commit()
    return AnswerFeedback(feedback=payload.feedback)


async def _stream_with_quota_refund(
    stream: AsyncIterator[str],
    *,
    db: Session,
    user_id: uuid.UUID | None,
    quota_day: date | None,
) -> AsyncIterator[str]:
    """Return the spent question when the stream ends without a ``done`` event."""

    completed = False
    try:
        async for chunk in stream:
            if chunk.startswith("event: done"):
                completed = True
            yield chunk
    finally:
        if quota_day is not None and not completed and user_id is not None:
            try:
                quota_service.refund_question(db, user_id, quota_day)
            except Exception:
                logger.exception("Failed to refund a chat question for user %s.", user_id)


def _require_class_access(db: Session, user: User, class_id: uuid.UUID) -> None:
    """Ensure the authenticated user can access the requested class."""

    clazz = db.query(Class).filter(Class.id == class_id).first()
    if clazz is None:
        raise HTTPException(status_code=404, detail="Class not found.")

    role_name = user.role.name
    if role_name != "ADMIN" and clazz.status == STATUS_ARCHIVED:
        raise HTTPException(status_code=404, detail="Class not found.")

    if role_name == "ADMIN":
        return

    if role_name == "TRAINER":
        is_primary_trainer = clazz.trainer_id == user.id
        is_co_trainer = (
            db.query(ClassTrainer)
            .filter(
                ClassTrainer.class_id == class_id,
                ClassTrainer.trainer_id == user.id,
            )
            .first()
            is not None
        )
        if is_primary_trainer or is_co_trainer:
            return
    else:
        enrollment = (
            db.query(Enrollment)
            .filter(
                Enrollment.class_id == class_id,
                Enrollment.student_id == user.id,
                Enrollment.status == "ACTIVE",
            )
            .first()
        )
        if enrollment is not None:
            return

    raise HTTPException(status_code=403, detail="You are not a member of this class.")


@router.get("/sources/{document_id}")
def open_source(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> FileResponse:
    """Open a cited source after enforcing its class access boundary."""

    record = db.query(Document).filter(Document.id == document_id).first()
    if record is None or record.status != document_service.STATUS_INDEXED:
        raise HTTPException(status_code=404, detail="Document not found.")

    _require_class_access(db=db, user=current_user, class_id=record.class_id)
    try:
        path = document_service.document_path(record)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Document file is not available.") from None
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Document file is not available.")

    return FileResponse(
        path=path,
        media_type=record.mime_type,
        filename=record.file_name,
        content_disposition_type="inline",
    )


class HighlightRequest(BaseModel):
    """Passages to mark on one or more pages of a cited PDF."""

    page: int = Field(ge=1)
    pages: list[int] = Field(default_factory=list)
    passages: list[str] = Field(default_factory=list, max_length=50)


@router.post("/sources/{document_id}/highlight")
def highlight_source(
    document_id: uuid.UUID,
    payload: HighlightRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Return the cited PDF with the passages used for the answer highlighted."""

    record = db.query(Document).filter(Document.id == document_id).first()
    if record is None or record.status != document_service.STATUS_INDEXED:
        raise HTTPException(status_code=404, detail="Document not found.")

    _require_class_access(db=db, user=current_user, class_id=record.class_id)
    if record.mime_type != "application/pdf":
        raise HTTPException(status_code=415, detail="Highlighting is only available for PDF files.")
    try:
        path = document_service.document_path(record)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Document file is not available.") from None
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Document file is not available.")

    content, best_page = pdf_highlight_service.highlight_pdf_with_page(
        path, payload.page, payload.passages, pages=payload.pages
    )
    return Response(
        content=content,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{record.file_name}"',
            "Access-Control-Expose-Headers": "X-Target-Page",
            "X-Target-Page": str(best_page),
        },
    )


@router.post("/sources/{document_id}/rects")
def highlight_source_rects(
    document_id: uuid.UUID,
    payload: HighlightRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return lightweight bounding boxes for cited passages without transferring full PDF."""

    record = db.query(Document).filter(Document.id == document_id).first()
    if record is None or record.status != document_service.STATUS_INDEXED:
        raise HTTPException(status_code=404, detail="Document not found.")

    _require_class_access(db=db, user=current_user, class_id=record.class_id)
    if record.mime_type != "application/pdf":
        raise HTTPException(status_code=415, detail="Highlighting is only available for PDF files.")
    try:
        path = document_service.document_path(record)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Document file is not available.") from None
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Document file is not available.")

    rects = pdf_highlight_service.get_highlight_rects(
        path, payload.page, payload.passages, pages=payload.pages
    )
    return {"document_id": str(document_id), "page": payload.page, "rects": rects}


@router.get("/quota", response_model=ChatQuotaResponse)
def get_chat_quota(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ChatQuotaResponse:
    """Return today's remaining questions without spending one."""

    status = quota_service.get_status(db, current_user)
    minimum, maximum = word_limit.word_limits()
    return ChatQuotaResponse(
        limit=status.limit,
        used=status.used,
        remaining=status.remaining,
        resets_at=status.resets_at,
        min_words=minimum,
        max_words=maximum,
    )


@router.get("/consent/pending", response_model=WebConsentPendingResponse)
def get_pending_consent(
    class_id: uuid.UUID,
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> WebConsentPendingResponse:
    """Return the unexpired consent offer for this exact owned conversation."""

    _require_class_access(db=db, user=current_user, class_id=class_id)
    offer = web_consent_service.get_pending_offer(
        db,
        user_id=current_user.id,
        class_id=class_id,
        session_id=session_id,
    )
    return WebConsentPendingResponse(
        offer=web_consent_service.offer_read(offer) if offer is not None else None
    )


@router.post("/consent/{offer_id}", response_model=None)
async def decide_web_consent(
    offer_id: uuid.UUID,
    payload: WebConsentDecisionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Decline one offer, or stream the accepted web answer as SSE."""

    _require_class_access(db=db, user=current_user, class_id=payload.class_id)
    try:
        outcome = await strict_chat_service.decide_consent(
            db=db,
            user_id=current_user.id,
            offer_id=offer_id,
            class_id=payload.class_id,
            session_id=payload.session_id,
            decision=payload.decision,
        )
    except strict_web_service.WebEvidenceError as exc:
        raise HTTPException(
            status_code=502,
            detail="Web search did not produce enough validated evidence.",
        ) from exc

    if isinstance(outcome, WebConsentResult):
        return JSONResponse(content=outcome.model_dump(mode="json"))
    return StreamingResponse(
        outcome,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("")
async def chat(
    payload: ChatRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Answer one question using sources scoped to the requested class."""

    _require_class_access(db=db, user=current_user, class_id=payload.class_id)

    history = []
    if payload.session_id is not None:
        history = chat_context_service.load_recent_exchanges(
            db=db,
            session_id=payload.session_id,
            user_id=current_user.id,
            class_id=payload.class_id,
        )

    quota = quota_service.consume_question(db, current_user)
    if quota.exhausted:
        raise HTTPException(
            status_code=429,
            detail=quota_service.limit_reached_message(quota),
        )

    stream = strict_chat_service.stream_chat(
        db=db,
        message=payload.message,
        class_id=payload.class_id,
        user_id=current_user.id,
        session_id=payload.session_id,
        history=history,
    )

    return StreamingResponse(
        _stream_with_quota_refund(
            stream,
            db=db,
            user_id=current_user.id,
            quota_day=quota.day,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
