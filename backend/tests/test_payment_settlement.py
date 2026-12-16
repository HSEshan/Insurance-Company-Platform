"""Unit tests for the simulated ``process_payment`` settlement (specs §9).

No database: a fake session answers ``scalar`` calls from a queue in the order
``settle_payment`` makes them (payment, installment, paid-to-date, customer user).
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.core.exceptions import AppError
from app.models.audit import AuditLog
from app.models.billing import Payment, PremiumSchedule
from app.models.enums import (
    NotificationType,
    PaymentMethod,
    PaymentStatus,
    PaymentType,
    PremiumScheduleStatus,
)
from app.models.notification import Notification
from app.services import payment_service
from app.services.payment_service import settle_payment, simulate_settlement


class QueueSession:
    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.added: list[object] = []
        self.commits = 0

    async def scalar(self, _statement):
        return self.answers.pop(0) if self.answers else None

    def add(self, obj) -> None:
        if getattr(obj, "id", "missing") is None:
            obj.id = uuid.uuid4()
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, _obj) -> None:
        return None

    def of(self, kind: type) -> list:
        return [row for row in self.added if isinstance(row, kind)]


def _payment(**overrides) -> Payment:
    fields: dict = {
        "id": uuid.uuid4(),
        "customer_id": uuid.uuid4(),
        "payment_type": PaymentType.premium,
        "amount": Decimal("120.00"),
        "method": PaymentMethod.ach,
        "status": PaymentStatus.pending,
    }
    fields.update(overrides)
    return Payment(**fields)


def _schedule(amount: str = "120.00") -> PremiumSchedule:
    return PremiumSchedule(
        id=uuid.uuid4(),
        policy_id=uuid.uuid4(),
        due_date=date.today() + timedelta(days=5),
        amount_due=Decimal(amount),
        status=PremiumScheduleStatus.upcoming,
    )


# --------------------------------------------------------------------------- #
# Pure decision rule
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("method", [PaymentMethod.ach, PaymentMethod.credit_card])
def test_electronic_test_amount_is_declined(method: PaymentMethod) -> None:
    decision = simulate_settlement(method, Decimal("49.13"))
    assert decision.status == PaymentStatus.failed
    assert decision.reason and "decline" in decision.reason


@pytest.mark.parametrize(
    "method", [PaymentMethod.check, PaymentMethod.wire, PaymentMethod.cash, None]
)
def test_manual_instruments_always_settle(method: PaymentMethod | None) -> None:
    assert simulate_settlement(method, Decimal("49.13")).status == PaymentStatus.completed


def test_ordinary_amounts_settle() -> None:
    for amount in ("0.01", "120.00", "1013.00", "49.31"):
        decision = simulate_settlement(PaymentMethod.credit_card, Decimal(amount))
        assert decision.status == PaymentStatus.completed
        assert decision.reason is None


# --------------------------------------------------------------------------- #
# settle_payment
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("status", "paid", "code"),
    [
        (PremiumScheduleStatus.waived, "0", "INSTALLMENT_WAIVED"),
        (PremiumScheduleStatus.paid, "120", "INSTALLMENT_ALREADY_PAID"),
        (PremiumScheduleStatus.upcoming, "0.01", "PAYMENT_EXCEEDS_BALANCE"),
    ],
)
async def test_settlement_refuses_uncollectible_amount(status, paid, code) -> None:
    schedule = _schedule()
    schedule.status = status
    payment = _payment(schedule_id=schedule.id)
    db = QueueSession(payment, schedule, Decimal(paid))

    with pytest.raises(AppError) as exc:
        await settle_payment(db, payment.id)

    assert exc.value.code == code
    assert payment.status == PaymentStatus.pending
    assert payment.processed_at is None and payment.reference_number is None
    assert not db.added and not db.commits


async def test_pending_premium_settles_and_marks_installment_paid() -> None:
    schedule = _schedule()
    payment = _payment(schedule_id=schedule.id)
    db = QueueSession(payment, schedule, Decimal("0"), Decimal("120.00"), uuid.uuid4())

    result = await settle_payment(db, payment.id)

    assert result.outcome == "completed"
    assert payment.status == PaymentStatus.completed
    assert payment.processed_at is not None
    assert payment.reference_number and payment.reference_number.startswith("ACH-")
    assert schedule.status == PremiumScheduleStatus.paid
    assert db.commits == 1

    (audit,) = db.of(AuditLog)
    assert audit.action == "payment.settled"
    assert audit.actor_id is None
    assert audit.old_value == {"status": "pending"}

    (notif,) = db.of(Notification)
    assert notif.type == NotificationType.payment_received
    assert result.notification_id == notif.id


async def test_declined_premium_fails_and_leaves_installment_open() -> None:
    schedule = _schedule()
    payment = _payment(
        schedule_id=schedule.id,
        amount=Decimal("120.13"),
        method=PaymentMethod.credit_card,
        reference_number="CARD-20261129-ABC123",
        notes="Phone payment",
    )
    db = QueueSession(payment, schedule, Decimal("0"), uuid.uuid4())

    result = await settle_payment(db, payment.id)

    assert result.outcome == "failed"
    assert payment.status == PaymentStatus.failed
    assert payment.reference_number == "CARD-20261129-ABC123"
    assert payment.notes and payment.notes.startswith("Phone payment | Simulated")
    assert schedule.status == PremiumScheduleStatus.upcoming
    assert [a.action for a in db.of(AuditLog)] == ["payment.failed"]
    (notif,) = db.of(Notification)
    assert notif.type == NotificationType.payment_due


async def test_claim_payout_disbursement_notifies_on_the_claim() -> None:
    payment = _payment(
        payment_type=PaymentType.claim_payout,
        claim_id=uuid.uuid4(),
        method=None,
        reference_number="PAY-CLM-2026-900001",
        amount=Decimal("2500.13"),
    )
    db = QueueSession(payment, uuid.uuid4())

    result = await settle_payment(db, payment.id)

    assert result.outcome == "completed"
    assert payment.reference_number == "PAY-CLM-2026-900001"
    (notif,) = db.of(Notification)
    assert notif.type == NotificationType.claim_status_changed
    assert notif.title == "Claim payout sent"


@pytest.mark.parametrize(
    "status",
    [
        PaymentStatus.completed,
        PaymentStatus.failed,
        PaymentStatus.voided,
        PaymentStatus.refunded,
    ],
)
async def test_non_pending_payment_is_left_alone(status: PaymentStatus) -> None:
    payment = _payment(status=status)
    db = QueueSession(payment)

    result = await settle_payment(db, payment.id)

    assert result.outcome == "skipped"
    assert result.status == status
    assert payment.status == status
    assert db.added == []
    assert db.commits == 0


async def test_running_twice_settles_once() -> None:
    payment = _payment(method=PaymentMethod.cash)
    user_id = uuid.uuid4()
    first = await settle_payment(QueueSession(payment, user_id), payment.id)
    second_db = QueueSession(payment, user_id)
    second = await settle_payment(second_db, payment.id)

    assert first.outcome == "completed"
    assert second.outcome == "skipped"
    assert second_db.added == []


async def test_missing_payment_is_reported_not_raised() -> None:
    db = QueueSession(None)
    result = await settle_payment(db, uuid.uuid4())
    assert result.outcome == "not_found"
    assert db.commits == 0


async def test_customer_without_login_still_settles() -> None:
    payment = _payment()
    db = QueueSession(payment, None)
    result = await settle_payment(db, payment.id)
    assert result.outcome == "completed"
    assert result.notification_id is None
    assert db.commits == 1


# --------------------------------------------------------------------------- #
# Celery entry point
# --------------------------------------------------------------------------- #
def test_task_queues_email_after_settling(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import notification_service
    from app.workers import tasks

    payment_id = uuid.uuid4()
    notif_id = uuid.uuid4()
    queued: list[uuid.UUID] = []

    async def fake_settle(_db, pid):
        assert pid == payment_id
        return payment_service.SettlementResult(
            pid, "completed", PaymentStatus.completed, notif_id
        )

    async def fake_with_session(work, *args):
        return await work(None, *args)

    monkeypatch.setattr(payment_service, "settle_payment", fake_settle)
    monkeypatch.setattr(tasks, "_with_session", fake_with_session)
    monkeypatch.setattr(tasks, "_run", lambda factory: __import__("asyncio").run(factory()))
    monkeypatch.setattr(notification_service, "queue_email", queued.append)

    summary = tasks.process_payment.run(str(payment_id))

    assert summary == {
        "payment_id": str(payment_id),
        "outcome": "completed",
        "status": "completed",
    }
    assert queued == [notif_id]
    assert tasks.process_payment.name == "app.workers.tasks.process_payment"
