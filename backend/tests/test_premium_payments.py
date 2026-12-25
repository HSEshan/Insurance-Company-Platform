"""Recording and voiding premium payments (money in, money reversed).

``record_premium_payment`` must refuse money it cannot place (waived or
already-settled installments, overpayment) and only staff may post it;
``void_payment`` is manager-only, single-shot, re-opens the installment it had
settled and is audited.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.core.exceptions import AppError, ForbiddenError, NotFoundError
from app.models.billing import Payment, PremiumSchedule
from app.models.enums import (
    PaymentMethod,
    PaymentStatus,
    PaymentType,
    PolicyStatus,
    PolicyType,
    PremiumScheduleStatus,
    UserRole,
)
from app.models.policy import Policy
from app.schemas.payment import PaymentCreate
from app.services import billing, notification_service, payment_service
from app.workers import tasks as worker_tasks
from tests.test_claim_access import FakeSession, make_user


class Ledger:
    """Stands in for ``billing.paid_to_date``: completed payments per schedule."""

    def __init__(self) -> None:
        self.payments: list[Payment] = []

    async def paid_to_date(self, _db, schedule_id: uuid.UUID) -> Decimal:
        return sum(
            (
                p.amount
                for p in self.payments
                if p.schedule_id == schedule_id and p.status == PaymentStatus.completed
            ),
            Decimal("0"),
        )


class LedgerSession(FakeSession):
    def __init__(self, ledger: Ledger, *rows: object) -> None:
        super().__init__(*rows)
        self.ledger = ledger

    def add(self, obj: object) -> None:
        super().add(obj)
        if isinstance(obj, Payment):
            if obj.id is None:
                obj.id = uuid.uuid4()
            self.ledger.payments.append(obj)


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> Ledger:
    async def _no_notification(*_a, **_k):
        return None

    book = Ledger()
    monkeypatch.setattr(billing, "paid_to_date", book.paid_to_date)
    monkeypatch.setattr(notification_service, "notify_customer", _no_notification)
    monkeypatch.setattr(worker_tasks, "enqueue", lambda *a, **k: None)
    return book


def make_policy() -> Policy:
    return Policy(
        id=uuid.uuid4(),
        policy_number="POL-2026-000777",
        customer_id=uuid.uuid4(),
        policy_type=PolicyType.auto,
        status=PolicyStatus.active,
        effective_date=date.today() - timedelta(days=30),
        expiration_date=date.today() + timedelta(days=335),
    )


def make_schedule(
    policy: Policy,
    *,
    amount_due: str = "150.00",
    due: date | None = None,
    status: PremiumScheduleStatus = PremiumScheduleStatus.due,
) -> PremiumSchedule:
    return PremiumSchedule(
        id=uuid.uuid4(),
        policy_id=policy.id,
        due_date=due or date.today(),
        amount_due=Decimal(amount_due),
        status=status,
    )


def pay(schedule: PremiumSchedule, amount: str, **kw) -> PaymentCreate:
    return PaymentCreate(
        schedule_id=schedule.id,
        amount=Decimal(amount),
        method=kw.pop("method", PaymentMethod.ach),
        **kw,
    )


def _actions(db: FakeSession) -> list[str]:
    return [getattr(o, "action", "") for o in db.added if hasattr(o, "action")]


# --------------------------------------------------------------------------- #
# record_premium_payment                                                       #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("role", [UserRole.customer, UserRole.adjuster])
async def test_only_staff_record_payments(ledger: Ledger, role: UserRole) -> None:
    policy = make_policy()
    schedule = make_schedule(policy)
    db = LedgerSession(ledger, schedule, policy)
    with pytest.raises(ForbiddenError):
        await payment_service.record_premium_payment(db, make_user(role), pay(schedule, "10"))
    assert ledger.payments == []


async def test_unknown_installment_is_404(ledger: Ledger) -> None:
    db = LedgerSession(ledger, None)
    with pytest.raises(NotFoundError) as exc:
        await payment_service.record_premium_payment(
            db, make_user(UserRole.agent), pay(make_schedule(make_policy()), "10")
        )
    assert exc.value.code == "SCHEDULE_NOT_FOUND"


async def test_waived_installment_takes_no_money(ledger: Ledger) -> None:
    policy = make_policy()
    schedule = make_schedule(policy, status=PremiumScheduleStatus.waived)
    db = LedgerSession(ledger, schedule, policy)
    with pytest.raises(AppError) as exc:
        await payment_service.record_premium_payment(
            db, make_user(UserRole.agent), pay(schedule, "10")
        )
    assert exc.value.code == "INSTALLMENT_WAIVED"
    assert ledger.payments == []


async def test_overpayment_is_refused(ledger: Ledger) -> None:
    policy = make_policy()
    schedule = make_schedule(policy, amount_due="150.00")
    db = LedgerSession(ledger, schedule, policy)
    with pytest.raises(AppError) as exc:
        await payment_service.record_premium_payment(
            db, make_user(UserRole.agent), pay(schedule, "150.01")
        )
    assert exc.value.code == "PAYMENT_EXCEEDS_BALANCE"
    assert ledger.payments == []


async def test_partial_then_remainder_settles_and_then_refuses_more(ledger: Ledger) -> None:
    policy = make_policy()
    schedule = make_schedule(policy, amount_due="150.00", due=date.today() + timedelta(days=5))
    agent = make_user(UserRole.agent)

    await payment_service.record_premium_payment(
        LedgerSession(ledger, schedule, policy), agent, pay(schedule, "100.00")
    )
    assert schedule.status == PremiumScheduleStatus.upcoming

    # The remaining balance is 50.00: one cent more is refused.
    with pytest.raises(AppError) as exc:
        await payment_service.record_premium_payment(
            LedgerSession(ledger, schedule, policy), agent, pay(schedule, "50.01")
        )
    assert exc.value.code == "PAYMENT_EXCEEDS_BALANCE"

    await payment_service.record_premium_payment(
        LedgerSession(ledger, schedule, policy), agent, pay(schedule, "50.00")
    )
    assert schedule.status == PremiumScheduleStatus.paid

    with pytest.raises(AppError) as exc:
        await payment_service.record_premium_payment(
            LedgerSession(ledger, schedule, policy), agent, pay(schedule, "0.01")
        )
    assert exc.value.code == "INSTALLMENT_ALREADY_PAID"
    assert sum(p.amount for p in ledger.payments) == Decimal("150.00")


@pytest.mark.parametrize("method", sorted(billing.SELF_REFERENCING_METHODS))
@pytest.mark.parametrize("reference", [None, " \t "])
async def test_paper_payments_need_a_reference_number(
    ledger: Ledger, method: PaymentMethod, reference: str | None
) -> None:
    policy = make_policy()
    schedule = make_schedule(policy)
    db = LedgerSession(ledger, schedule, policy)
    with pytest.raises(AppError) as exc:
        await payment_service.record_premium_payment(
            db,
            make_user(UserRole.agent),
            pay(schedule, "10", method=method, reference_number=reference),
        )
    assert exc.value.code == "REFERENCE_REQUIRED"


async def test_recorded_payment_is_bound_to_policy_owner_and_audited(ledger: Ledger) -> None:
    policy = make_policy()
    schedule = make_schedule(policy)
    agent = make_user(UserRole.agent)
    db = LedgerSession(ledger, schedule, policy)

    payment = await payment_service.record_premium_payment(
        db, agent, pay(schedule, "150.00", method=PaymentMethod.credit_card)
    )

    assert payment.customer_id == policy.customer_id
    assert payment.payment_type == PaymentType.premium
    assert payment.status == PaymentStatus.completed
    assert payment.created_by == agent.id
    assert payment.reference_number.startswith("CARD-")
    audit = next(o for o in db.added if getattr(o, "action", None) == "payment.recorded")
    assert audit.actor_id == agent.id
    assert audit.new_value["amount"] == "150.00"
    assert audit.new_value["policy_id"] == str(policy.id)
    assert db.commits == 1


# --------------------------------------------------------------------------- #
# void_payment                                                                 #
# --------------------------------------------------------------------------- #
def completed_payment(schedule: PremiumSchedule | None, amount: str = "150.00") -> Payment:
    return Payment(
        id=uuid.uuid4(),
        schedule_id=schedule.id if schedule else None,
        customer_id=uuid.uuid4(),
        payment_type=PaymentType.premium if schedule else PaymentType.claim_payout,
        amount=Decimal(amount),
        method=PaymentMethod.ach,
        status=PaymentStatus.completed,
        notes="Paid by phone",
    )


@pytest.mark.parametrize(
    "role", [UserRole.customer, UserRole.agent, UserRole.adjuster]
)
async def test_only_managers_void_payments(ledger: Ledger, role: UserRole) -> None:
    payment = completed_payment(None)
    db = LedgerSession(ledger, payment)
    with pytest.raises(ForbiddenError):
        await payment_service.void_payment(db, payment.id, make_user(role), "mistake")
    assert payment.status == PaymentStatus.completed


async def test_payment_cannot_be_voided_twice(ledger: Ledger) -> None:
    payment = completed_payment(None)
    payment.status = PaymentStatus.voided
    db = LedgerSession(ledger, payment)
    with pytest.raises(AppError) as exc:
        await payment_service.void_payment(db, payment.id, make_user(UserRole.manager), "x")
    assert exc.value.code == "PAYMENT_ALREADY_VOIDED"
    assert db.commits == 0


async def test_void_reopens_the_installment_and_is_audited(ledger: Ledger) -> None:
    policy = make_policy()
    schedule = make_schedule(policy, due=date.today() - timedelta(days=3))
    agent = make_user(UserRole.agent)
    payment = await payment_service.record_premium_payment(
        LedgerSession(ledger, schedule, policy), agent, pay(schedule, "150.00")
    )
    assert schedule.status == PremiumScheduleStatus.paid

    manager = make_user(UserRole.manager)
    db = LedgerSession(ledger, payment, schedule)
    await payment_service.void_payment(db, payment.id, manager, "Bounced")

    assert payment.status == PaymentStatus.voided
    assert "Bounced" in payment.notes
    # Past due again once the money is reversed.
    assert schedule.status == PremiumScheduleStatus.overdue
    audit = next(o for o in db.added if getattr(o, "action", None) == "payment.voided")
    assert audit.actor_id == manager.id
    assert audit.old_value == {"status": "completed"}
    assert audit.new_value == {"status": "voided", "reason": "Bounced"}
    assert db.commits == 1


async def test_voided_money_can_be_paid_again(ledger: Ledger) -> None:
    policy = make_policy()
    schedule = make_schedule(policy, due=date.today() + timedelta(days=1))
    agent = make_user(UserRole.agent)
    first = await payment_service.record_premium_payment(
        LedgerSession(ledger, schedule, policy), agent, pay(schedule, "150.00")
    )
    await payment_service.void_payment(
        LedgerSession(ledger, first, schedule), first.id, make_user(UserRole.manager), "NSF"
    )
    await payment_service.record_premium_payment(
        LedgerSession(ledger, schedule, policy), agent, pay(schedule, "150.00")
    )
    assert schedule.status == PremiumScheduleStatus.paid
