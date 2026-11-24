"""Teacher analytics aggregates for one class (AI-214)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.user import User
from app.routers.class_config import _require_class_teacher
from app.schemas.analytics import ClassAnalyticsRead
from app.services import analytics_service

router = APIRouter(prefix="/api/classes/{class_id}/analytics", tags=["analytics"])


@router.get("", response_model=ClassAnalyticsRead)
def get_class_analytics(
    class_id: uuid.UUID,
    days: Annotated[int, Query(description="Trailing window in days: 7, 30 or 90")] = 30,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ClassAnalyticsRead:
    """Three aggregates plus action suggestions for the teacher analytics page.

    Every number is computed by ``analytics_service`` from real backend
    aggregates, so the client never counts a paginated page (AC-02).
    """
    if days not in analytics_service.ALLOWED_DAYS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"days must be one of {list(analytics_service.ALLOWED_DAYS)}.",
        )
    clazz = _require_class_teacher(db, current_user, class_id)
    return analytics_service.build_class_analytics(db, clazz, days)
