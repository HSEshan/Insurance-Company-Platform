"""FastAPI dependencies that apply ``core.rate_limit`` rules to routes.

Use in a route decorator: ``dependencies=[Depends(limit_by_ip(rate_limit.LOGIN))]``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import Depends, Request
from redis.asyncio import Redis

from app.api.deps import get_current_user
from app.core import rate_limit
from app.core.redis_client import get_redis
from app.models.user import User


def client_ip(request: Request) -> str:
    """The address the edge proxy saw.

    In production the host Nginx sets ``X-Real-IP`` to ``$remote_addr`` and the
    API listens on 127.0.0.1 only, so the header can't be forged from outside.
    ``X-Forwarded-For`` is not used here: its first entry is client-controlled.
    """
    real_ip = request.headers.get("X-Real-IP", "").strip()
    if real_ip:
        return real_ip
    if request.client:
        return request.client.host
    return "unknown"


def limit_by_ip(rule: rate_limit.RateLimit) -> Callable[..., Awaitable[None]]:
    async def dependency(request: Request, redis: Redis = Depends(get_redis)) -> None:
        await rate_limit.hit(redis, rule, f"ip:{client_ip(request)}")

    return dependency


def limit_by_user(rule: rate_limit.RateLimit) -> Callable[..., Awaitable[None]]:
    async def dependency(
        current_user: User = Depends(get_current_user),
        redis: Redis = Depends(get_redis),
    ) -> None:
        await rate_limit.hit(redis, rule, f"user:{current_user.id}")

    return dependency
