"""Money and status changes lock their row before checking it.

Production runs READ COMMITTED, so two requests that both read "approved" or the
same balance would both go through. The in-memory sessions can't show that and
SQLite drops ``FOR UPDATE``, so these compile the statements for PostgreSQL.
"""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from app.core.exceptions import NotFoundError
from app.models.billing import Payment
from app.models.enums import EndorsementStatus, PaymentStatus, UserRole
from app.models.policy import Endorsement
from app.services import (
    claim_service,
    endorsement_service,
    notification_service,
    payment_service,
    policy_service,
    quote_service,
    scheduler_service,
)

ID = uuid.uuid4()


class RecordingSession:
    """Answers ``scalar`` from a queue, then finds nothing."""

    def __init__(self, *rows: object) -> None:
        self.rows = list(rows)
        self.statements: list[Any] = []

    async def scalar(self, statement: Any) -> object:
        self.statements.append(statement)
        return self.rows.pop(0) if self.rows else None

    async def scalars(self, statement: Any) -> Any:
        self.statements.append(statement)
        return MagicMock(all=lambda: [])

    async def stream_scalars(self, statement):
        rows = (await self.scalars(statement)).all()

        async def batches(size):
            if rows:
                yield rows

        result = MagicMock()
        result.partitions = batches
        result.__aiter__.return_value = rows
        return result

    async def commit(self) -> None:
        return None


def locked_table(statement: Any) -> str | None:
    sql = str(statement.compile(dialect=postgresql.dialect()))
    if "FOR UPDATE" not in sql:
        return None
    assert statement.get_execution_options().get("populate_existing") is True
    assert "JOIN" not in sql  # PostgreSQL refuses FOR UPDATE across an outer join
    return statement.get_final_froms()[0].name


def actor() -> Any:
    return MagicMock(role=UserRole.manager)


CASES = {
    "assign_claim": ("claims", lambda db: claim_service.assign_claim(db, ID, ID, actor())),
    "investigate": (
        "claims",
        lambda db: claim_service.start_investigation(db, ID, actor()),
    ),
    "request_info": ("claims", lambda db: claim_service.request_info(db, ID, actor(), "x")),
    "dispute": ("claims", lambda db: claim_service.dispute_claim(db, ID, actor(), "x")),
    "add_note": ("claims", lambda db: claim_service.add_note(db, ID, actor(), MagicMock())),
    "pay_claim": ("claims", lambda db: claim_service.pay_claim(db, ID, actor())),
    "close_claim": ("claims", lambda db: claim_service.close_claim(db, ID, actor())),
    "collect": (
        "premium_schedules",
        lambda db: payment_service.record_premium_payment(
            db, actor(), MagicMock(schedule_id=ID)
        ),
    ),
    "void": ("payments", lambda db: payment_service.void_payment(db, ID, actor(), "x")),
    "bind": ("quotes", lambda db: policy_service.bind_quote(db, ID, actor())),
    "cancel": ("policies", lambda db: policy_service.cancel_policy(db, ID, "x", actor())),
    "reinstate": ("policies", lambda db: policy_service.reinstate_policy(db, ID, actor())),
    "update_quote": ("quotes", lambda db: quote_service.update_quote(db, ID, MagicMock())),
    "submit_quote": ("quotes", lambda db: quote_service.submit_quote(db, ID, actor())),
    "approve_quote": ("quotes", lambda db: quote_service.approve_quote(db, ID, actor())),
    "reject_quote": ("quotes", lambda db: quote_service.reject_quote(db, ID, actor(), "x")),
    "request_endorsement": (
        "policies",
        lambda db: endorsement_service.create_endorsement(db, ID, actor(), MagicMock()),
    ),
    "approve_endorsement": (
        "endorsements",
        lambda db: endorsement_service.approve_endorsement(db, ID, ID, actor()),
    ),
    "reject_endorsement": (
        "endorsements",
        lambda db: endorsement_service.reject_endorsement(db, ID, ID, actor()),
    ),
}


@pytest.mark.parametrize("case", CASES)
async def test_first_read_locks_the_row(case: str) -> None:
    table, call = CASES[case]
    db = RecordingSession()
    with pytest.raises(NotFoundError):
        await call(db)
    assert locked_table(db.statements[0]) == table


async def test_voiding_locks_the_installment_it_reopens() -> None:
    payment = Payment(id=ID, status=PaymentStatus.completed, schedule_id=uuid.uuid4())
    db = RecordingSession(payment)
    with pytest.raises(NotFoundError):
        await payment_service.void_payment(db, ID, actor(), "x")
    assert [locked_table(s) for s in db.statements] == ["payments", "premium_schedules"]


async def test_approving_an_endorsement_locks_the_premium_it_changes() -> None:
    db = RecordingSession(Endorsement(id=ID, status=EndorsementStatus.pending))
    with pytest.raises(NotFoundError):
        await endorsement_service.approve_endorsement(db, ID, ID, actor())
    assert [locked_table(s) for s in db.statements] == ["endorsements", "policies"]


async def test_overdue_sweep_locks_installments_in_a_fixed_order() -> None:
    db = RecordingSession()
    await scheduler_service.check_overdue_premiums(db)
    assert locked_table(db.statements[0]) == "premium_schedules"
    assert "ORDER BY premium_schedules.id" in str(db.statements[0])


async def test_lapse_rechecks_each_policy_under_a_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = MagicMock(id=ID)
    installment = MagicMock(amount_due=100)

    async def unpaid(*_: object):
        return {ID: (installment, 0)}

    monkeypatch.setattr(scheduler_service, "_lapse_balances", unpaid)
    db = RecordingSession()  # then the locked re-read finds nothing active

    async def active(_: Any) -> Any:
        return MagicMock(all=lambda: [policy])

    db.scalars = active  # type: ignore[method-assign]
    db.begin_nested = nullcontext
    lapsed, emails, failed = await scheduler_service._lapse_policies_past_grace(
        db, today=scheduler_service.business_today(), blocked=set()
    )
    assert (lapsed, emails, failed) == (0, [], 0)
    assert locked_table(db.statements[-1]) == "policies"


async def test_plain_reads_do_not_lock() -> None:
    for read in (
        payment_service.get_schedule,
        payment_service.get_payment,
        policy_service.get_policy,
        quote_service.get_quote,
    ):
        db = RecordingSession()
        with pytest.raises(NotFoundError):
            await read(db, ID)
        assert locked_table(db.statements[0]) is None


async def test_email_delivery_locks_and_refreshes_before_skipping_sent_notification() -> None:
    db = RecordingSession(MagicMock(sent_via_email=True))
    assert await notification_service.deliver_email(db, ID) is True
    [statement] = db.statements
    assert locked_table(statement) == "notifications"
