"""Shared async Redis client used for caching and login-attempt throttling."""

from redis.asyncio import Redis

from app.core.config import settings

# Fail fast instead of hanging a request when Redis stops answering (a refused
# connection already fails at once). Only short commands run on this client;
# there are no blocking reads, so a 5 s socket timeout is safe.
REDIS_CONNECT_TIMEOUT = 2.0
REDIS_SOCKET_TIMEOUT = 5.0

redis_client: Redis = Redis.from_url(
    str(settings.REDIS_URL),
    encoding="utf-8",
    decode_responses=True,
    socket_connect_timeout=REDIS_CONNECT_TIMEOUT,
    socket_timeout=REDIS_SOCKET_TIMEOUT,
)


async def get_redis() -> Redis:
    return redis_client
