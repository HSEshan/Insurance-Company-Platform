"""Optional protection for repeated create requests."""

import hashlib
import json
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, Request, Response
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.api.deps import get_current_user
from app.core.exceptions import AppError, ConflictError
from app.core.redis_client import get_redis
from app.models.user import User

logger = logging.getLogger(__name__)

# Both completion and cleanup must leave a newer owner's reservation alone.
_FINISH = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if ARGV[2] == '' then return redis.call('DEL', KEYS[1]) end
return redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
"""


@dataclass
class Submission:
    replay_id: uuid.UUID | None = None
    created_id: uuid.UUID | None = None


async def reserve(
    request: Request,
    response: Response,
    user: User = Depends(get_current_user),
    redis: Redis = Depends(get_redis),
    idempotency_key: str | None = Header(None, pattern=r"^[A-Za-z0-9_-]{8,128}$"),
) -> AsyncIterator[Submission | None]:
    if idempotency_key is None or not await request.body():
        yield None
        return

    key = f"idem:{user.id}:{request.method}:{request.url.path}:{idempotency_key}"
    try:
        payload = await request.json()
    except ValueError:
        # Leave non-JSON input to FastAPI body validation.
        yield None
        return
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(body.encode()).hexdigest()
    reservation = f"{digest}:pending:{uuid.uuid4()}"
    replay_id = None
    try:
        while not await redis.set(key, reservation, ex=60, nx=True):
            saved = await redis.get(key)
            if saved is None:
                continue  # Released between SET and GET. Compete for ownership again.
            if isinstance(saved, bytes):
                saved = saved.decode()
            previous, state, value = saved.split(":")
            if previous != digest:
                raise AppError(
                    "This key was used with different form values.",
                    status_code=422,
                    code="IDEMPOTENCY_KEY_REUSED",
                )
            if state == "pending":
                raise ConflictError("Submission in progress.", code="IDEMPOTENCY_IN_PROGRESS")
            replay_id = uuid.UUID(value)
            break
    except (RedisError, OSError, ValueError):
        logger.warning("Idempotency unavailable, allowing request")
        yield None
        return

    if replay_id is not None:
        response.headers["Idempotency-Replayed"] = "true"
        yield Submission(replay_id=replay_id)
        return

    submission = Submission()
    try:
        yield submission
    finally:
        # Keyed on the committed row, not on the response: if building the reply
        # fails afterwards, a retry must find the row instead of adding another.
        # A crash after SQL commit but before this Redis write can allow a duplicate.
        created = submission.created_id
        result = f"{digest}:done:{created}" if created is not None else ""
        try:
            await redis.eval(_FINISH, 1, key, reservation, result, 86400)
        except (RedisError, OSError):
            logger.warning("Could not finalize idempotency reservation")


CreateSubmission = Annotated[Submission | None, Depends(reserve, scope="function")]
