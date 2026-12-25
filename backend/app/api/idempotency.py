"""Optional protection for repeated create requests."""

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, Request, Response
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.database import get_db
from app.core.exceptions import AppError, ConflictError
from app.models.idempotency import IdempotencyKey
from app.models.user import User


@dataclass(frozen=True)
class Submission:
    created_id: uuid.UUID
    replay_id: uuid.UUID | None = None


async def _insert(db: AsyncSession, row: IdempotencyKey) -> bool:
    stmt = (
        insert(IdempotencyKey)
        .values(
            user_id=row.user_id,
            operation=row.operation,
            key=row.key,
            body_digest=row.body_digest,
            created_id=row.created_id,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "operation", "key"])
        .returning(IdempotencyKey.created_id)
    )
    previous = await db.scalar(select(func.current_setting("lock_timeout")))
    await db.scalar(select(func.set_config("lock_timeout", "3s", True)))
    try:
        inserted = await db.scalar(stmt)
    except DBAPIError as exc:
        # A failed statement aborts the transaction. get_db rolls it back.
        if getattr(exc.orig, "sqlstate", None) == "55P03":
            raise ConflictError(
                "Submission in progress.", code="IDEMPOTENCY_IN_PROGRESS"
            ) from exc
        raise
    await db.scalar(select(func.set_config("lock_timeout", previous, True)))
    return inserted is not None


async def reserve(
    request: Request,
    response: Response,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(None, pattern=r"^[A-Za-z0-9_-]{8,128}$"),
) -> Submission | None:
    if idempotency_key is None or not await request.body():
        return None

    try:
        payload = await request.json()
    except ValueError:
        # Leave non-JSON input to FastAPI body validation.
        return None
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(body.encode()).hexdigest()
    row = IdempotencyKey(
        created_id=uuid.uuid4(),
        user_id=user.id,
        operation=f"{request.method} {request.url.path}",
        key=idempotency_key,
        body_digest=digest,
    )
    while not await _insert(db, row):
        saved = await db.scalar(
            select(IdempotencyKey).filter_by(
                user_id=row.user_id, operation=row.operation, key=row.key
            )
        )
        if saved is None:
            continue  # Cleanup deleted the expired key after the conflict.
        if saved.body_digest != digest:
            raise AppError(
                "This key was used with different form values.",
                status_code=422,
                code="IDEMPOTENCY_KEY_REUSED",
            )
        response.headers["Idempotency-Replayed"] = "true"
        return Submission(saved.created_id, replay_id=saved.created_id)
    return Submission(row.created_id)


CreateSubmission = Annotated[Submission | None, Depends(reserve)]
