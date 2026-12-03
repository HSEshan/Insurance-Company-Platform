"""Contact verification and two-factor authentication endpoints.

Mounted under ``/auth`` next to the core auth routes. Everything except the
sign-in challenge (``/auth/mfa/verify`` and ``/auth/mfa/resend``, which take the
short-lived ``mfa_token`` from ``/auth/login``) requires a normal access token.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.api.openapi_docs import error_responses
from app.api.rate_limit import limit_by_ip, limit_by_user
from app.core import rate_limit
from app.core.database import get_db
from app.core.redis_client import get_redis
from app.models.user import User
from app.schemas.auth import LoginResult
from app.schemas.common import Envelope, ok
from app.schemas.mfa import (
    CodeDispatch,
    EnableOtpMfaRequest,
    MfaResendRequest,
    MfaVerifyRequest,
    PasswordConfirmRequest,
    PhoneVerificationRequest,
    RecoveryCodesResult,
    SecurityStatus,
    TotpSetup,
    VerifyCodeRequest,
)
from app.services import auth_service, mfa_service, verification_service

router = APIRouter(prefix="/auth", tags=["mfa"])


@router.get(
    "/security",
    response_model=Envelope[SecurityStatus],
    summary="Get security status",
    description="Verification and 2FA state for the current user.",
    responses=error_responses(401, 403),
)
async def security_status(current_user: User = Depends(get_current_user)) -> dict:
    return ok(mfa_service.build_status(current_user))


# --------------------------------------------------------------------------- #
# Email / phone verification                                                   #
# --------------------------------------------------------------------------- #
@router.post(
    "/verify/email/send",
    response_model=Envelope[CodeDispatch],
    summary="Send an email verification code",
    responses=error_responses(401, 403, 409, 429),
    dependencies=[Depends(limit_by_user(rate_limit.CODE_SEND))],
)
async def send_email_verification(
    current_user: User = Depends(get_current_user),
    redis: Redis = Depends(get_redis),
) -> dict:
    return ok(await verification_service.send_email_code(redis, current_user))


@router.post(
    "/verify/email/confirm",
    response_model=Envelope[SecurityStatus],
    summary="Confirm email verification",
    responses=error_responses(400, 401, 403, 422, 429),
    dependencies=[Depends(limit_by_user(rate_limit.CODE_CONFIRM))],
)
async def confirm_email_verification(
    payload: VerifyCodeRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict:
    user = await verification_service.confirm_email(db, redis, current_user, payload.code)
    return ok(mfa_service.build_status(user))


@router.post(
    "/verify/phone/send",
    response_model=Envelope[CodeDispatch],
    summary="Send a phone verification code",
    responses=error_responses(401, 403, 409, 422, 429),
    dependencies=[Depends(limit_by_user(rate_limit.CODE_SEND))],
)
async def send_phone_verification(
    payload: PhoneVerificationRequest,
    current_user: User = Depends(get_current_user),
    redis: Redis = Depends(get_redis),
) -> dict:
    return ok(
        await verification_service.send_phone_code(redis, current_user, payload.phone)
    )


@router.post(
    "/verify/phone/confirm",
    response_model=Envelope[SecurityStatus],
    summary="Confirm phone verification",
    responses=error_responses(400, 401, 403, 409, 422, 429),
    dependencies=[Depends(limit_by_user(rate_limit.CODE_CONFIRM))],
)
async def confirm_phone_verification(
    payload: VerifyCodeRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict:
    user = await verification_service.confirm_phone(db, redis, current_user, payload.code)
    return ok(mfa_service.build_status(user))


# --------------------------------------------------------------------------- #
# 2FA management                                                               #
# --------------------------------------------------------------------------- #
@router.post(
    "/mfa/totp/setup",
    response_model=Envelope[TotpSetup],
    summary="Begin authenticator-app setup",
    description="Requires the current password. Returns the TOTP secret and QR code.",
    responses=error_responses(401, 403, 422),
)
async def begin_totp_setup(
    payload: PasswordConfirmRequest,
    current_user: User = Depends(get_current_user),
    redis: Redis = Depends(get_redis),
) -> dict:
    return ok(await mfa_service.begin_totp_setup(redis, current_user, payload.password))


@router.post(
    "/mfa/totp/confirm",
    response_model=Envelope[RecoveryCodesResult],
    summary="Confirm authenticator-app setup",
    description="Verifies a TOTP code and enables 2FA, returning recovery codes.",
    responses=error_responses(400, 401, 403, 422),
)
async def confirm_totp_setup(
    payload: VerifyCodeRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict:
    return ok(await mfa_service.confirm_totp_setup(db, redis, current_user, payload.code))


@router.post(
    "/mfa/enable",
    response_model=Envelope[RecoveryCodesResult],
    summary="Enable email or SMS 2FA",
    description="Requires a verified email or phone for the chosen method.",
    responses=error_responses(401, 403, 409, 422),
)
async def enable_code_mfa(
    payload: EnableOtpMfaRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return ok(
        await mfa_service.enable_otp_method(
            db, current_user, payload.method, payload.password
        )
    )


@router.post(
    "/mfa/disable",
    response_model=Envelope[SecurityStatus],
    summary="Disable 2FA",
    description="Requires the current password.",
    responses=error_responses(401, 403, 409, 422),
)
async def disable_mfa(
    payload: PasswordConfirmRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return ok(await mfa_service.disable(db, current_user, payload.password))


@router.post(
    "/mfa/recovery-codes",
    response_model=Envelope[RecoveryCodesResult],
    summary="Regenerate recovery codes",
    description="Requires the current password; previous codes stop working.",
    responses=error_responses(401, 403, 409, 422),
)
async def regenerate_recovery_codes(
    payload: PasswordConfirmRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return ok(
        await mfa_service.regenerate_recovery_codes(db, current_user, payload.password)
    )


# --------------------------------------------------------------------------- #
# Sign-in challenge (no access token yet)                                      #
# --------------------------------------------------------------------------- #
@router.post(
    "/mfa/verify",
    response_model=Envelope[LoginResult],
    summary="Complete an MFA login challenge",
    description="Second step of login: exchanges the challenge token and a code for tokens.",
    responses=error_responses(400, 401, 422, 429),
    dependencies=[Depends(limit_by_ip(rate_limit.MFA_VERIFY))],
)
async def verify_mfa_challenge(
    payload: MfaVerifyRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict:
    return ok(
        await auth_service.complete_mfa_challenge(db, redis, payload.mfa_token, payload.code)
    )


@router.post(
    "/mfa/resend",
    response_model=Envelope[CodeDispatch],
    summary="Resend an MFA login code",
    description="For email/SMS 2FA during the login challenge.",
    responses=error_responses(400, 401, 422, 429),
    dependencies=[Depends(limit_by_ip(rate_limit.MFA_RESEND))],
)
async def resend_mfa_code(
    payload: MfaResendRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict:
    return ok(await auth_service.resend_mfa_code(db, redis, payload.mfa_token))
