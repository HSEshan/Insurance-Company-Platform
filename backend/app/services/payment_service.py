"""Premium billing commands: recording payments and voiding them.

The arithmetic and the status rules live in ``services/billing.py``; this module
owns authorization, validation, and persistence.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, ForbiddenError, NotFoundError
from app.models.billing import Payment, PremiumSchedule
from app.models.claim import Claim
from app.models.customer import Customer
from app.models.enums import (
    NotificationType,
    PaymentMethod,
    PaymentStatus,
    PaymentType,
    PremiumScheduleStatus,
    UserRole,
)
from app.models.policy import Policy
from app.models.user import User
from app.schemas.payment import PaymentCreate, PaymentRead
from app.services import audit_service, billing, notification_service, policy_service

# Adjusters work claims, not billing — the permission matrix in specs §4 gives
# them no visibility into payments at all.
_PAYMENT_VIEWERS: frozenset[UserRole] = frozenset(
    {UserRole.customer, UserRole.agent, UserRole.manager, UserRole.super_admin}
)
_RECORDERS: frozenset[UserRole] = frozenset(
    {UserRole.agent, UserRole.manager, UserRole.super_admin}
)
_VOIDERS: frozenset[UserRole] = frozenset({UserRole.manager, UserRole.super_admin})

_STAFF: frozenset[UserRole] = frozenset(
    {UserRole.agent, UserRole.manager, UserRole.super_admin}
)


async def get_schedule(
    db: AsyncSession, schedule_id: uuid.UUID, *, for_update: bool = False
) -> PremiumSchedule:
    stmt = select(PremiumSchedule).where(PremiumSchedule.id == schedule_id)
    if for_update:
        # Held until the caller commits; refreshes a copy already in the session.
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    schedule = await db.scalar(stmt)
    if schedule is None:
        raise NotFoundError("Installment not found.", code="SCHEDULE_NOT_FOUND")
    return schedule


async def get_payment(
    db: AsyncSession, payment_id: uuid.UUID, *, for_update: bool = False
) -> Payment:
    stmt = select(Payment).where(Payment.id == payment_id)
    if for_update:
        # Held until the caller commits; refreshes a copy already in the session.
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    payment = await db.scalar(stmt)
    if payment is None:
        raise NotFoundError("Payment not found.", code="PAYMENT_NOT_FOUND")
    return payment


# --------------------------------------------------------------------------- #
# Access control
# --------------------------------------------------------------------------- #
async def assert_can_view_payments(db: AsyncSession, actor: User) -> None:
    if actor.role not in _PAYMENT_VIEWERS:
        raise ForbiddenError("You do not have access to payment records.")


async def _customer_id_for(db: AsyncSession, actor: User) -> uuid.UUID | None:
    customer = await db.scalar(select(Customer).where(Customer.user_id == actor.id))
    return customer.id if customer else None


async def assert_payment_access(db: AsyncSession, payment: Payment, actor: User) -> None:
    await assert_can_view_payments(db, actor)
    if actor.role in _STAFF:
        return
    if payment.customer_id != await _customer_id_for(db, actor):
        raise ForbiddenError("You do not have access to this payment.")


async def get_receipt_payment(
    db: AsyncSession, payment_id: uuid.UUID, actor: User
) -> Payment:
    """Load a payment for its receipt: same access as viewing it, completed only."""
    payment = await get_payment(db, payment_id)
    await assert_payment_access(db, payment, actor)
    if payment.status != PaymentStatus.completed:
        raise AppError(
            "A receipt is only available for completed payments.",
            code="PAYMENT_NOT_COMPLETED",
            status_code=409,
        )
    return payment


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
async def _check_installment_balance(
    db: AsyncSession, schedule: PremiumSchedule, amount: Decimal
) -> None:
    if schedule.status == PremiumScheduleStatus.waived:
        raise AppError(
            "This installment has been waived and cannot take a payment.",
            code="INSTALLMENT_WAIVED",
            status_code=409,
        )

    already_paid = await billing.paid_to_date(db, schedule.id)
    balance = billing.outstanding_balance(schedule.amount_due, already_paid)
    if balance <= billing.ZERO:
        raise AppError(
            "This installment is already paid in full.",
            code="INSTALLMENT_ALREADY_PAID",
            status_code=409,
        )
    # There is no credit-balance model here, so money with nowhere to go is
    # refused rather than silently absorbed.
    if amount > balance:
        raise AppError(
            f"Payment exceeds the outstanding balance of ${balance:,.2f} "
            f"on this installment.",
            code="PAYMENT_EXCEEDS_BALANCE",
            status_code=422,
        )


async def record_premium_payment(
    db: AsyncSession,
    actor: User,
    payload: PaymentCreate,
    *,
    created_id: uuid.UUID | None = None,
) -> Payment:
    if actor.role not in _RECORDERS:
        raise ForbiddenError("Only an agent or manager can record payments.")

    # Locked before the balance is read, so two collections can't both pass it.
    # Lock order everywhere: payment, then installment, then policy.
    schedule = await get_schedule(db, payload.schedule_id, for_update=True)
    policy = await policy_service.get_policy(db, schedule.policy_id)
    await policy_service.assert_policy_access(db, policy, actor)

    await _check_installment_balance(db, schedule, payload.amount)

    if payload.method in billing.SELF_REFERENCING_METHODS and not (
        payload.reference_number or ""
    ).strip():
        raise AppError(
            f"A reference number is required for {payload.method.value} payments.",
            code="REFERENCE_REQUIRED",
            status_code=422,
        )

    payment = Payment(
        id=created_id or uuid.uuid4(),
        schedule_id=schedule.id,
        customer_id=policy.customer_id,
        payment_type=PaymentType.premium,
        amount=payload.amount,
        method=payload.method,
        status=PaymentStatus.completed,
        reference_number=payload.reference_number
        or billing.build_reference_number(payload.method),
        processed_at=datetime.now(UTC),
        notes=payload.notes,
        created_by=actor.id,
    )
    db.add(payment)
    await db.flush()
    await audit_service.record(
        db,
        action="payment.recorded",
        entity_type="payment",
        entity_id=payment.id,
        actor=actor,
        new_value={
            "amount": str(payload.amount),
            "method": payload.method.value,
            "schedule_id": str(schedule.id),
            "policy_id": str(policy.id),
        },
    )

    await _refresh_schedule_status(db, schedule)
    notif = await notification_service.notify_customer(
        db,
        policy.customer_id,
        notification_type=NotificationType.payment_received,
        title="Payment received",
        body=(
            f"We recorded a {payload.method.value.replace('_', ' ')} payment of "
            f"${payload.amount:,.2f} for policy {policy.policy_number}."
        ),
        related_entity_type="payment",
        related_entity_id=payment.id,
    )
    await db.commit()
    await db.refresh(payment)
    if notif:
        notification_service.queue_email(notif.id)
    return payment


async def void_payment(
    db: AsyncSession, payment_id: uuid.UUID, actor: User, reason: str
) -> Payment:
    if actor.role not in _VOIDERS:
        raise ForbiddenError("Only a manager can void a payment.")

    payment = await get_payment(db, payment_id, for_update=True)
    if payment.status == PaymentStatus.voided:
        raise AppError(
            "This payment has already been voided.",
            code="PAYMENT_ALREADY_VOIDED",
            status_code=409,
        )

    old_status = payment.status.value
    payment.status = PaymentStatus.voided
    stamp = datetime.now(UTC).date().isoformat()
    payment.notes = f"{payment.notes + ' | ' if payment.notes else ''}Voided {stamp}: {reason}"

    # Reversing the money must reopen the installment it settled, otherwise the
    # policy would look current on a balance that is owed again.
    if payment.schedule_id:
        schedule = await get_schedule(db, payment.schedule_id, for_update=True)
        await db.flush()
        await _refresh_schedule_status(db, schedule)

    await audit_service.record(
        db,
        action="payment.voided",
        entity_type="payment",
        entity_id=payment.id,
        actor=actor,
        old_value={"status": old_status},
        new_value={"status": PaymentStatus.voided.value, "reason": reason},
    )
    await db.commit()
    await db.refresh(payment)
    return payment


async def _refresh_schedule_status(
    db: AsyncSession, schedule: PremiumSchedule
) -> None:
    schedule.status = billing.resolve_schedule_status(
        amount_due=schedule.amount_due,
        amount_paid=await billing.paid_to_date(db, schedule.id),
        due_date=schedule.due_date,
        today=date.today(),
        current=schedule.status,
    )


# --------------------------------------------------------------------------- #
# Listing
# --------------------------------------------------------------------------- #
def _payment_query() -> Select:
    """Payments with the context a list view needs, in a single round trip."""
    return (
        select(
            Payment,
            Policy.policy_number,
            Claim.claim_number,
            User.first_name,
            User.last_name,
        )
        .outerjoin(PremiumSchedule, PremiumSchedule.id == Payment.schedule_id)
        .outerjoin(Policy, Policy.id == PremiumSchedule.policy_id)
        .outerjoin(Claim, Claim.id == Payment.claim_id)
        .outerjoin(Customer, Customer.id == Payment.customer_id)
        .outerjoin(User, User.id == Customer.user_id)
    )


def _to_read(row) -> PaymentRead:
    payment, policy_number, claim_number, first_name, last_name = row
    read = PaymentRead.model_validate(payment)
    read.policy_number = policy_number
    read.claim_number = claim_number
    read.customer_name = (
        f"{first_name} {last_name}".strip() if first_name or last_name else None
    )
    return read


async def list_payments(
    db: AsyncSession,
    actor: User,
    *,
    policy_id: uuid.UUID | None = None,
    customer_id: uuid.UUID | None = None,
    payment_type: PaymentType | None = None,
    status: PaymentStatus | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[PaymentRead], int]:
    await assert_can_view_payments(db, actor)

    stmt = _payment_query()
    count_stmt = (
        select(func.count(Payment.id))
        .outerjoin(PremiumSchedule, PremiumSchedule.id == Payment.schedule_id)
        .outerjoin(Policy, Policy.id == PremiumSchedule.policy_id)
    )

    if actor.role == UserRole.customer:
        # Scope to the caller's own ledger rather than filtering in the UI.
        own_customer_id = await _customer_id_for(db, actor)
        if own_customer_id is None:
            return [], 0
        stmt = stmt.where(Payment.customer_id == own_customer_id)
        count_stmt = count_stmt.where(Payment.customer_id == own_customer_id)

    if customer_id is not None:
        stmt = stmt.where(Payment.customer_id == customer_id)
        count_stmt = count_stmt.where(Payment.customer_id == customer_id)
    if policy_id is not None:
        stmt = stmt.where(PremiumSchedule.policy_id == policy_id)
        count_stmt = count_stmt.where(PremiumSchedule.policy_id == policy_id)
    if payment_type is not None:
        stmt = stmt.where(Payment.payment_type == payment_type)
        count_stmt = count_stmt.where(Payment.payment_type == payment_type)
    if status is not None:
        stmt = stmt.where(Payment.status == status)
        count_stmt = count_stmt.where(Payment.status == status)

    total = int(await db.scalar(count_stmt) or 0)
    rows = await db.execute(
        stmt.order_by(Payment.created_at.desc(), Payment.id.desc()).limit(limit).offset(offset)
    )
    return [_to_read(row) for row in rows], total


async def get_payment_read(
    db: AsyncSession, payment_id: uuid.UUID, actor: User
) -> PaymentRead:
    payment = await get_payment(db, payment_id)
    await assert_payment_access(db, payment, actor)
    row = (await db.execute(_payment_query().where(Payment.id == payment_id))).first()
    if row is None:
        raise NotFoundError("Payment not found.", code="PAYMENT_NOT_FOUND")
    return _to_read(row)


# --------------------------------------------------------------------------- #
# Simulated settlement (specs §9 ``process_payment``)
# --------------------------------------------------------------------------- #
# Electronic payments are simulated end to end. To keep demos and tests
# predictable the processor is deterministic rather than random: an ACH or card
# amount ending in 13 cents is declined, the classic "test decline" convention.
# Paper and manual instruments (check, wire, cash) were already verified by the
# agent who keyed them in, so they always settle.
_ELECTRONIC_METHODS: frozenset[PaymentMethod] = frozenset(
    {PaymentMethod.ach, PaymentMethod.credit_card}
)
_DECLINE_CENTS = Decimal("0.13")


@dataclass(frozen=True)
class SettlementDecision:
    status: PaymentStatus
    reason: str | None = None


@dataclass(frozen=True)
class SettlementResult:
    payment_id: uuid.UUID
    outcome: str  # "completed", "failed", "skipped" or "not_found"
    status: PaymentStatus | None
    notification_id: uuid.UUID | None = None


def simulate_settlement(
    method: PaymentMethod | None, amount: Decimal
) -> SettlementDecision:
    """Decide how the simulated processor answers. Pure, so it is unit-testable."""
    if method in _ELECTRONIC_METHODS and amount % 1 == _DECLINE_CENTS:
        label = method.value.replace("_", " ") if method else "payment"
        return SettlementDecision(
            PaymentStatus.failed, f"Simulated {label} decline (test amount)."
        )
    return SettlementDecision(PaymentStatus.completed)


async def settle_payment(db: AsyncSession, payment_id: uuid.UUID) -> SettlementResult:
    """Move one ``pending`` payment to ``completed`` or ``failed``.

    Idempotent: the row is locked, and anything no longer ``pending`` (already
    settled, voided, refunded, or settled by a concurrent run) is left alone, so
    a retried or duplicated task never double-posts or double-notifies. Commits
    on success; the caller queues the email for ``notification_id`` afterwards.
    """
    payment = await db.scalar(
        select(Payment)
        .where(Payment.id == payment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if payment is None:
        return SettlementResult(payment_id, "not_found", None)
    if payment.status != PaymentStatus.pending:
        return SettlementResult(payment_id, "skipped", payment.status)

    decision = simulate_settlement(payment.method, payment.amount)
    schedule = None
    if payment.schedule_id:
        schedule = await get_schedule(db, payment.schedule_id, for_update=True)
        if decision.status == PaymentStatus.completed:
            # Check before a flush can count this payment toward its own balance.
            await _check_installment_balance(db, schedule, payment.amount)

    payment.status = decision.status
    payment.processed_at = datetime.now(UTC)
    if not payment.reference_number and payment.method is not None:
        payment.reference_number = billing.build_reference_number(payment.method)
    if decision.reason:
        payment.notes = (
            f"{payment.notes + ' | ' if payment.notes else ''}{decision.reason}"
        )

    if schedule is not None:
        await db.flush()
        await _refresh_schedule_status(db, schedule)

    succeeded = decision.status == PaymentStatus.completed
    await audit_service.record(
        db,
        action="payment.settled" if succeeded else "payment.failed",
        entity_type="payment",
        entity_id=payment.id,
        old_value={"status": PaymentStatus.pending.value},
        new_value={
            "status": decision.status.value,
            "reference_number": payment.reference_number,
            "reason": decision.reason,
        },
    )

    amount = f"${payment.amount:,.2f}"
    if payment.payment_type == PaymentType.claim_payout:
        notif_type = NotificationType.claim_status_changed
        title = "Claim payout sent" if succeeded else "Claim payout could not be sent"
        body = (
            f"Your claim payout of {amount} was disbursed "
            f"(reference {payment.reference_number})."
            if succeeded
            else f"Your claim payout of {amount} could not be disbursed. "
            "Our team will follow up."
        )
    elif succeeded:
        notif_type = NotificationType.payment_received
        title = "Payment received"
        body = (
            f"Your payment of {amount} has been processed "
            f"(reference {payment.reference_number})."
        )
    else:
        notif_type = NotificationType.payment_due
        title = "Payment could not be processed"
        body = (
            f"Your payment of {amount} was declined. "
            "Please try again or use another payment method."
        )
    notif = await notification_service.notify_customer(
        db,
        payment.customer_id,
        notification_type=notif_type,
        title=title,
        body=body,
        related_entity_type="payment",
        related_entity_id=payment.id,
    )
    await db.commit()
    return SettlementResult(
        payment.id,
        decision.status.value,
        decision.status,
        notif.id if notif else None,
    )
