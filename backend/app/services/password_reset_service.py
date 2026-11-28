"""Forgot-password flow: emailed, time-limited, single-use reset links.

The link carries a signed ``password_reset`` JWT (``PASSWORD_RESET_TTL_MINUTES``,
default 1 hour, per specs §6.1). Instead of tracking used tokens in Redis, the
token embeds a short fingerprint of the user's current password hash: once the
password changes (through this flow or any other), every outstanding link stops
working.

Requesting a reset never reveals whether an account exists: the response is the
same for unknown, deactivated, throttled and shared-demo addresses. Unlike the
verification codes, the link is never echoed back in the API response, even
with ``OTP_EXPOSE_SIMULATED_CODES`` on, because whoever asks for a reset is not
yet authenticated.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import uuid
from urllib.parse import quote

import jwt
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppError, AuthError
from app.core.security import create_password_reset_token, decode_token, hash_password
from app.models.user import User
from app.services import audit_service, mfa_service
from app.services.auth_service import _lockout_key as lockout_key
from app.services.delivery import get_email_sender, mask_email

logger = logging.getLogger(__name__)

GENERIC_MESSAGE = (
    "If an account exists for that email, we've sent a link to reset the password."
)
_INVALID_LINK = "This reset link is invalid or has expired. Request a new one."


def _cooldown_key(email: str) -> str:
    return f"password_reset:cooldown:{email.lower()}"


def password_fingerprint(hashed_password: str) -> str:
    """Short keyed digest of the stored hash; changes whenever the password does."""
    digest = hmac.new(
        settings.SECRET_KEY.encode(), hashed_password.encode(), hashlib.sha256
    ).hexdigest()
    return digest[:16]


def build_reset_token(user: User) -> str:
    return create_password_reset_token(
        str(user.id), extra_claims={"pwf": password_fingerprint(user.hashed_password)}
    )


def build_reset_link(token: str) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}/reset-password?token={quote(token)}"


def reset_blocked_reason(user: User) -> str | None:
    """Shared demo logins can't be reset: it would lock out every other visitor."""
    if mfa_service.mfa_locked_reason(user) is None:
        return None
    return "Shared demo accounts can't reset their password. Register your own account."


def _reset_message(link: str) -> tuple[str, str]:
    subject = f"{settings.APP_NAME}: reset your password"
    body = (
        "We received a request to reset the password for your account.\n\n"
        f"Open this link to choose a new password:\n{link}\n\n"
        f"The link expires in {settings.PASSWORD_RESET_TTL_MINUTES} minutes and "
        "works once. If you didn't ask for this, you can ignore this email; your "
        "password won't change."
    )
    return subject, body


async def _find_user(db: AsyncSession, email: str) -> User | None:
    return await db.scalar(select(User).where(func.lower(User.email) == email.lower()))


async def request_reset(db: AsyncSession, redis: Redis, email: str) -> str:
    """Email a reset link if the address belongs to an eligible account.

    Always returns ``GENERIC_MESSAGE`` so callers can't probe for accounts.
    """
    cooldown = settings.PASSWORD_RESET_COOLDOWN_SECONDS
    if cooldown > 0 and not await redis.set(
        _cooldown_key(email), "1", ex=cooldown, nx=True
    ):
        return GENERIC_MESSAGE

    user = await _find_user(db, email)
    if user is None or not user.is_active or reset_blocked_reason(user):
        logger.info("password reset requested for ineligible address %s", mask_email(email))
        return GENERIC_MESSAGE

    subject, body = _reset_message(build_reset_link(build_reset_token(user)))
    receipt = await get_email_sender().send(to=user.email, subject=subject, body=body)
    await audit_service.record(
        db,
        action="auth.password_reset_requested",
        entity_type="user",
        entity_id=user.id,
        actor=user,
        new_value={"delivered": receipt.delivered, "provider": receipt.provider},
        commit=True,
    )
    return GENERIC_MESSAGE


def _user_id_from_token(token: str) -> tuple[uuid.UUID, str]:
    try:
        payload = decode_token(token)
    except jwt.PyJWTError:
        raise AuthError(_INVALID_LINK, code="INVALID_RESET_TOKEN", status_code=400) from None
    if payload.get("type") != "password_reset" or not payload.get("pwf"):
        raise AuthError(_INVALID_LINK, code="INVALID_RESET_TOKEN", status_code=400)
    try:
        return uuid.UUID(str(payload.get("sub"))), str(payload["pwf"])
    except (ValueError, TypeError):
        raise AuthError(_INVALID_LINK, code="INVALID_RESET_TOKEN", status_code=400) from None


async def reset_password(
    db: AsyncSession, redis: Redis, token: str, new_password: str
) -> None:
    user_id, fingerprint = _user_id_from_token(token)
    user = await db.scalar(select(User).where(User.id == user_id))
    if (
        user is None
        or not user.is_active
        or not hmac.compare_digest(fingerprint, password_fingerprint(user.hashed_password))
    ):
        # Covers a link that was already used: the password (and so the
        # fingerprint) has changed since it was issued.
        raise AuthError(_INVALID_LINK, code="INVALID_RESET_TOKEN", status_code=400)
    blocked = reset_blocked_reason(user)
    if blocked:
        raise AppError(blocked, code="DEMO_ACCOUNT_LOCKED", status_code=403)

    user.hashed_password = hash_password(new_password)
    user.must_reset_password = False
    await audit_service.record(
        db,
        action="auth.password_reset",
        entity_type="user",
        entity_id=user.id,
        actor=user,
        new_value={"must_reset_password": False},
    )
    await db.commit()
    # Proving email ownership is enough to lift a lockout from failed logins.
    await redis.delete(lockout_key(user.email))
