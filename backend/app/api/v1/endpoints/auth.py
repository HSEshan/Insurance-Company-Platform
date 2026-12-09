"""Authentication endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, status
from fastapi.security import HTTPAuthorizationCredentials
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import bearer_scheme, get_current_user
from app.api.openapi_docs import error_responses
from app.api.rate_limit import limit_by_ip
from app.core import rate_limit
from app.core.database import get_db
from app.core.redis_client import get_redis
from app.models.user import User
from app.schemas.auth import (
    AuthResult,
    ForgotPasswordRequest,
    LoginRequest,
    LoginResult,
    LogoutRequest,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TokenPair,
)
from app.schemas.common import Envelope, ok
from app.schemas.user import ChangePasswordRequest, UserRead
from app.services import auth_service, password_reset_service

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/register",
    response_model=Envelope[AuthResult],
    status_code=status.HTTP_201_CREATED,
    summary="Register a customer account",
    description="Public self-registration for customers. Staff are created by a Super Admin.",
    responses=error_responses(409, 422),
)
async def register(
    payload: RegisterRequest, db: AsyncSession = Depends(get_db)
) -> dict:
    result = await auth_service.register_customer(db, payload)
    return ok(result)


@router.post(
    "/login",
    response_model=Envelope[LoginResult],
    summary="Log in",
    description=(
        "Exchanges email and password for tokens, or returns an MFA challenge when 2FA is "
        "enabled."
    ),
    responses=error_responses(401, 403, 422, 429),
    dependencies=[Depends(limit_by_ip(rate_limit.LOGIN))],
)
async def login(
    payload: LoginRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict:
    result = await auth_service.authenticate(
        db, redis, payload.email, payload.password
    )
    return ok(result)


@router.post(
    "/refresh",
    response_model=Envelope[TokenPair],
    summary="Refresh tokens",
    description=(
        "Exchanges a valid refresh token for a new token pair in the same session. "
        "Refresh tokens of a logged-out session are rejected with 401."
    ),
    responses=error_responses(401, 422),
)
async def refresh(
    payload: RefreshRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict:
    tokens = await auth_service.refresh_tokens(db, redis, payload.refresh_token)
    return ok(tokens)


@router.post(
    "/logout",
    response_model=Envelope[dict],
    summary="Log out",
    description=(
        "Revokes the caller's session server-side: the access token and every refresh "
        "token of the session (including ones already rotated away) are rejected with "
        "401 from then on. Send the current `refresh_token` in the body so sessions "
        "started before session ids existed are revoked too; the body is optional. "
        "Returns 503 if the revocation store is unavailable; the client should discard "
        "its tokens either way."
    ),
    responses=error_responses(401, 403, 422, 503),
)
async def logout(
    payload: LogoutRequest | None = Body(default=None),
    current_user: User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    redis: Redis = Depends(get_redis),
) -> dict:
    # ``get_current_user`` has validated this same bearer token.
    assert credentials is not None
    await auth_service.logout(
        redis,
        current_user,
        credentials.credentials,
        payload.refresh_token if payload else None,
    )
    return ok({"message": "Logged out successfully."})


@router.post(
    "/forgot-password",
    response_model=Envelope[dict],
    summary="Request a password reset",
    description="Always returns the same message so account existence is not revealed.",
    responses=error_responses(422, 429),
    dependencies=[Depends(limit_by_ip(rate_limit.FORGOT_PASSWORD))],
)
async def forgot_password(
    payload: ForgotPasswordRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict:
    message = await password_reset_service.request_reset(db, redis, str(payload.email))
    return ok({"message": message})


@router.post(
    "/reset-password",
    response_model=Envelope[dict],
    summary="Reset password with a token",
    description="Completes a password reset and revokes earlier sessions.",
    responses=error_responses(400, 401, 403, 422, 429),
    dependencies=[Depends(limit_by_ip(rate_limit.RESET_PASSWORD))],
)
async def reset_password(
    payload: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict:
    await password_reset_service.reset_password(
        db, redis, payload.token, payload.new_password
    )
    return ok({"message": "Your password has been reset. You can sign in now."})


@router.get(
    "/me",
    response_model=Envelope[UserRead],
    summary="Get the current user",
    description="Returns the authenticated user's account.",
    responses=error_responses(401, 403),
)
async def me(current_user: User = Depends(get_current_user)) -> dict:
    return ok(UserRead.model_validate(current_user))


@router.post(
    "/change-password",
    response_model=Envelope[AuthResult],
    summary="Change password",
    description=(
        "Requires the current password. Returns a fresh token pair; earlier sessions are "
        "revoked."
    ),
    responses=error_responses(401, 403, 422),
)
async def change_password(
    payload: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    # Returns a fresh token pair: the change revokes all earlier sessions.
    return ok(await auth_service.change_password(db, current_user, payload))
