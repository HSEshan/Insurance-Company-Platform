"""Super-Admin staff / employee management endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import MAX_PAGE, SUPER_ADMIN_ONLY, require_roles
from app.api.openapi_docs import error_responses
from app.core.database import get_db
from app.models.enums import UserRole
from app.models.user import User
from app.schemas.common import Envelope, Meta, ok
from app.schemas.staff import (
    OpenWorkSummary,
    StaffCreate,
    StaffCreateResult,
    StaffDeactivate,
    StaffUpdate,
)
from app.schemas.user import UserRead
from app.services import staff_service

router = APIRouter(prefix="/admin/users", tags=["admin"])


@router.get(
    "",
    response_model=Envelope[list[UserRead]],
    summary="List staff users",
    description="Super Admin only. Filter by role; inactive users included by default.",
    responses=error_responses(401, 403, 422),
)
async def list_staff(
    role: UserRole | None = Query(None),
    include_inactive: bool = Query(True),
    page: int = Query(1, ge=1, le=MAX_PAGE),
    per_page: int = Query(50, ge=1, le=200),
    _: User = Depends(require_roles(*SUPER_ADMIN_ONLY)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    users, total = await staff_service.list_staff(
        db,
        role=role,
        include_inactive=include_inactive,
        page=page,
        per_page=per_page,
    )
    return ok(
        [UserRead.model_validate(u) for u in users],
        meta=Meta(page=page, per_page=per_page, total=total),
    )


@router.post(
    "",
    response_model=Envelope[StaffCreateResult],
    status_code=status.HTTP_201_CREATED,
    summary="Create a staff user",
    description="Super Admin only. Returns the new user plus a one-time temporary password.",
    responses=error_responses(401, 403, 409, 422),
)
async def create_staff(
    payload: StaffCreate,
    current_user: User = Depends(require_roles(*SUPER_ADMIN_ONLY)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    result = await staff_service.create_staff(db, current_user, payload)
    return ok(result)


@router.get(
    "/{user_id}",
    response_model=Envelope[UserRead],
    summary="Get a staff user",
    description="Super Admin only.",
    responses=error_responses(401, 403, 404, 422),
)
async def get_staff(
    user_id: uuid.UUID,
    _: User = Depends(require_roles(*SUPER_ADMIN_ONLY)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    user = await staff_service.get_staff_user(db, user_id)
    return ok(UserRead.model_validate(user))


@router.get(
    "/{user_id}/open-work",
    response_model=Envelope[OpenWorkSummary],
    summary="Summarise a staff user's open work",
    description=(
        "Super Admin only. Counts of open claims, quotes and endorsements to reassign before"
        " deactivation."
    ),
    responses=error_responses(401, 403, 404, 422),
)
async def get_open_work(
    user_id: uuid.UUID,
    _: User = Depends(require_roles(*SUPER_ADMIN_ONLY)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    user = await staff_service.get_staff_user(db, user_id)
    return ok(await staff_service.open_work(db, user))


@router.patch(
    "/{user_id}",
    response_model=Envelope[UserRead],
    summary="Update a staff user",
    description="Super Admin only. Changes name, phone or role.",
    responses=error_responses(401, 403, 404, 409, 422),
)
async def update_staff(
    user_id: uuid.UUID,
    payload: StaffUpdate,
    current_user: User = Depends(require_roles(*SUPER_ADMIN_ONLY)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    user = await staff_service.update_staff(db, current_user, user_id, payload)
    return ok(UserRead.model_validate(user))


@router.post(
    "/{user_id}/deactivate",
    response_model=Envelope[UserRead],
    summary="Deactivate a staff user",
    description=(
        "Super Admin only. Optionally reassigns open work; the last active Super Admin "
        "cannot be deactivated."
    ),
    responses=error_responses(401, 403, 404, 409, 422),
)
async def deactivate_staff(
    user_id: uuid.UUID,
    payload: StaffDeactivate,
    current_user: User = Depends(require_roles(*SUPER_ADMIN_ONLY)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    user = await staff_service.deactivate_staff(db, current_user, user_id, payload)
    return ok(UserRead.model_validate(user))


@router.post(
    "/{user_id}/reactivate",
    response_model=Envelope[UserRead],
    summary="Reactivate a staff user",
    description="Super Admin only.",
    responses=error_responses(401, 403, 404, 409, 422),
)
async def reactivate_staff(
    user_id: uuid.UUID,
    current_user: User = Depends(require_roles(*SUPER_ADMIN_ONLY)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    user = await staff_service.reactivate_staff(db, current_user, user_id)
    return ok(UserRead.model_validate(user))


@router.post(
    "/{user_id}/reset-password",
    response_model=Envelope[StaffCreateResult],
    summary="Reset a staff user's password",
    description=(
        "Super Admin only. Issues a new temporary password and revokes existing sessions."
    ),
    responses=error_responses(401, 403, 404, 409, 422),
)
async def reset_staff_password(
    user_id: uuid.UUID,
    current_user: User = Depends(require_roles(*SUPER_ADMIN_ONLY)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    result = await staff_service.reset_temp_password(db, current_user, user_id)
    return ok(result)
