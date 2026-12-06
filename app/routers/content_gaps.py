"""Router for Content Gap Analytics (AI-91, Phase 3)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.user import User
from app.routers.class_config import _require_class_teacher
from app.schemas.content_gap import ContentGapDashboardResponse, ContentGapDigestResponse
from app.services import content_gap_digest_service, content_gap_service

router = APIRouter(prefix="/api/classes/{class_id}/content-gaps", tags=["content-gaps"])


@router.get("", response_model=ContentGapDashboardResponse)
def get_content_gaps(
    class_id: uuid.UUID,
    days: int = Query(default=30, ge=1, le=365, description="Lookback window in days (7, 30, 90)."),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ContentGapDashboardResponse:
    """Retrieve Content Gap analytics dashboard with deduplication and reason grouping."""
    _require_class_teacher(db, current_user, class_id)
    return content_gap_service.compute_content_gap_dashboard(
        db, class_id, force_refresh=False, days=days
    )


@router.post("/refresh", response_model=ContentGapDashboardResponse)
def refresh_content_gaps(
    class_id: uuid.UUID,
    days: int = Query(default=30, ge=1, le=365, description="Lookback window in days (7, 30, 90)."),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ContentGapDashboardResponse:
    """Force recomputation of Content Gap analytics, bypassing L1+L2 caches."""
    _require_class_teacher(db, current_user, class_id)
    content_gap_service.clear_dashboard_cache(class_id, db=db)
    return content_gap_service.compute_content_gap_dashboard(
        db, class_id, force_refresh=True, days=days
    )


@router.get("/digest", response_model=ContentGapDigestResponse)
def get_content_gap_digest(
    class_id: uuid.UUID,
    window_days: int | None = Query(
        default=None,
        ge=1,
        le=90,
        description="Override the configured digest window length, in days.",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ContentGapDigestResponse:
    """Return the most recent stored weekly digest, grouped by syllabus unit (AI-196).

    The digest is a stored snapshot, separate from the 30-day dashboard. When
    none has been generated for this class yet, one is computed on demand so the
    teacher never sees an empty page.
    """

    _require_class_teacher(db, current_user, class_id)
    digest = content_gap_digest_service.read_digest(db, class_id, window_days=window_days)
    if digest is None:
        digest = content_gap_digest_service.generate_digest(db, class_id, window_days=window_days)
    return digest


@router.post("/digest/refresh", response_model=ContentGapDigestResponse)
def refresh_content_gap_digest(
    class_id: uuid.UUID,
    window_days: int | None = Query(
        default=None,
        ge=1,
        le=90,
        description="Override the configured digest window length, in days.",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ContentGapDigestResponse:
    """Regenerate the weekly digest now, replacing the stored snapshot (AI-196)."""

    _require_class_teacher(db, current_user, class_id)
    try:
        return content_gap_digest_service.generate_digest(db, class_id, window_days=window_days)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The content gap digest could not be generated.",
        ) from exc
