"""Server-side session revocation (logout) backed by a Redis blocklist.

Every token pair carries a ``sid`` (session id) claim. Login, registration and
a password change start a new session; ``/auth/refresh`` copies the presented
refresh token's session id into the new pair, so one id covers every access
and refresh token the session ever minted. Logout blocklists that id, which
kills the whole session at once, including refresh tokens rotated away
earlier that a thief may still hold.

Tokens issued before ``sid`` existed have no such claim; their own ``jti``
stands in for it (and a refresh of one carries that ``jti`` forward as the new
``sid``), so they keep working until they expire and can still be revoked.
"""

from __future__ import annotations

import logging
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.exceptions import AppError

logger = logging.getLogger(__name__)

_KEY_PREFIX = "auth:revoked-session:"


def session_id(payload: dict[str, Any]) -> str | None:
    """The id a token is revoked under: ``sid``, or ``jti`` for older tokens."""
    for claim in ("sid", "jti"):
        value = payload.get(claim)
        if isinstance(value, str) and value:
            return value
    return None


def _key(sid: str) -> str:
    return f"{_KEY_PREFIX}{sid}"


def _ttl_seconds() -> int:
    # Every token of a session was issued no later than its logout, so none
    # outlives one refresh lifetime from now. After that the entry is moot.
    return settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60


async def is_revoked(redis: Redis, payload: dict[str, Any]) -> bool:
    """True when the token's session was logged out.

    Fails open: if Redis is unreachable the token is treated as live. This
    check runs on every authenticated request, so failing closed would sign
    every user out and take the whole API down for the length of a Redis
    outage. The trade-off is that a logged-out token can be used again while
    Redis is down; it still dies at its ``exp``, and password-change revocation
    (``pwf``) does not depend on Redis at all.
    """
    sid = session_id(payload)
    if sid is None:
        return False
    try:
        return bool(await redis.exists(_key(sid)))
    except RedisError:
        logger.warning("Session blocklist unavailable; allowing token", exc_info=True)
        return False


async def revoke(redis: Redis, *payloads: dict[str, Any]) -> None:
    """Blocklist the sessions of the given token payloads.

    Unlike the check, this fails loudly: telling a user they are signed out
    while their tokens still work would be worse than an honest error. The
    client clears its own tokens either way.
    """
    sids = {sid for sid in map(session_id, payloads) if sid is not None}
    try:
        for sid in sids:
            await redis.set(_key(sid), "1", ex=_ttl_seconds())
    except RedisError:
        logger.warning("Could not record logout in the session blocklist", exc_info=True)
        raise AppError(
            "We couldn't end your session on the server. Please try again shortly.",
            code="LOGOUT_UNAVAILABLE",
            status_code=503,
        ) from None
