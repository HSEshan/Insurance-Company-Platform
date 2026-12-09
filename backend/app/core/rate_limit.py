"""Fixed-window request rate limiting backed by Redis.

Complements the per-account lockouts in ``auth_service`` / ``otp_service``:
those stop guessing against one account, this stops one client from spraying
many accounts (or flooding the reset/code senders). Counters live on the
shared Redis client (db 0) under ``ratelimit:*`` keys that expire with their
window, so there is nothing to clean up.

If Redis is unreachable the limiter fails open and logs a warning: an outage
of the cache should not take sign-in down with it.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.exceptions import AppError

logger = logging.getLogger(__name__)


class RateLimitError(AppError):
    status_code = 429
    code = "RATE_LIMITED"

    def __init__(self, retry_after: int) -> None:
        super().__init__(
            "Too many requests. Please wait a moment and try again.",
            details={"retry_after_seconds": retry_after},
        )
        self.headers = {"Retry-After": str(retry_after)}


@dataclass(frozen=True)
class RateLimit:
    """``limit`` requests per ``window_seconds`` for one bucket."""

    name: str
    limit: int
    window_seconds: int


# Per client IP for anonymous endpoints, per user for signed-in ones. Generous
# enough that a person (or an office behind one NAT) never notices.
LOGIN = RateLimit("login", limit=20, window_seconds=60)
FORGOT_PASSWORD = RateLimit("forgot_password", limit=5, window_seconds=15 * 60)
RESET_PASSWORD = RateLimit("reset_password", limit=10, window_seconds=15 * 60)
MFA_VERIFY = RateLimit("mfa_verify", limit=10, window_seconds=60)
MFA_RESEND = RateLimit("mfa_resend", limit=5, window_seconds=5 * 60)
CODE_SEND = RateLimit("code_send", limit=5, window_seconds=15 * 60)
CODE_CONFIRM = RateLimit("code_confirm", limit=10, window_seconds=15 * 60)


def bucket_key(rule: RateLimit, subject: str, now: float) -> tuple[str, int]:
    """Redis key for the current window and the seconds left in it."""
    window = int(now // rule.window_seconds)
    retry_after = rule.window_seconds - int(now % rule.window_seconds)
    return f"ratelimit:{rule.name}:{subject}:{window}", max(retry_after, 1)


async def hit(
    redis: Redis, rule: RateLimit, subject: str, *, now: float | None = None
) -> None:
    """Count one request; raise ``RateLimitError`` once the bucket is over its limit."""
    if not settings.RATE_LIMIT_ENABLED:
        return
    key, retry_after = bucket_key(rule, subject, time.time() if now is None else now)
    try:
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, rule.window_seconds)
    except (RedisError, OSError) as exc:
        logger.warning("Rate limiter unavailable, allowing request (%s): %s", rule.name, exc)
        return
    if count > rule.limit:
        logger.info("Rate limit hit: %s for %s", rule.name, subject)
        raise RateLimitError(retry_after)
