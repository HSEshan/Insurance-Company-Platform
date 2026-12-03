"""Row locks on fraud-scored claims.

SQLite drops ``FOR UPDATE``, so these compile the captured statements with the
PostgreSQL dialect to make sure a refactor cannot silently drop the lock.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from app.core.exceptions import NotFoundError
from app.services import claim_service


class RecordingSession:
    """Records every statement passed to ``scalar`` and finds nothing."""

    def __init__(self) -> None:
        self.statements: list[Any] = []

    async def scalar(self, statement: Any) -> None:
        self.statements.append(statement)
        return None


def _locks(statement: Any) -> bool:
    sql = str(statement.compile(dialect=postgresql.dialect()))
    return "FOR UPDATE" in sql


async def test_rescore_locks_claim_row() -> None:
    db = RecordingSession()
    assert await claim_service.rescore_claim_fraud(db, uuid.uuid4()) is None  # type: ignore[arg-type]
    assert len(db.statements) == 1
    assert _locks(db.statements[0])


Decision = Callable[[Any, uuid.UUID, Any, Any], Awaitable[Any]]


@pytest.mark.parametrize(
    "decision",
    [
        claim_service.approve_claim,
        claim_service.reject_claim,
        claim_service.resolve_dispute,
    ],
    ids=["approve", "reject", "resolve_dispute"],
)
async def test_decisions_lock_claim_row_before_status_check(decision: Decision) -> None:
    db = RecordingSession()
    with pytest.raises(NotFoundError):
        await decision(db, uuid.uuid4(), MagicMock(), MagicMock())
    # The claim load is the first statement and carries FOR UPDATE.
    assert db.statements and _locks(db.statements[0])
    assert db.statements[0].get_execution_options().get("populate_existing") is True


async def test_plain_claim_reads_do_not_lock() -> None:
    db = RecordingSession()
    with pytest.raises(NotFoundError):
        await claim_service.get_claim_for(db, uuid.uuid4(), MagicMock())  # type: ignore[arg-type]
    assert not _locks(db.statements[0])
