"""Scheduled maintenance jobs: overdue premiums, lapses, storage cleanup.

These functions are plain async services so unit tests (and a future admin
"run now" button) can call them without going through Celery. The worker
tasks in ``app.workers`` are thin wrappers that ``asyncio.run`` them.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import batched

from sqlalchemy import delete, func, select
from sqlalchemy.exc import DBAPIError, DisconnectionError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import storage
from app.core.config import settings
from app.core.dates import business_today
from app.core.storage import Bucket
from app.models.billing import Payment, PremiumSchedule
from app.models.customer import Customer
from app.models.document import Document
from app.models.enums import (
    NotificationType,
    PaymentStatus,
    PolicyStatus,
    PremiumScheduleStatus,
    UserRole,
)
from app.models.idempotency import IdempotencyKey
from app.models.notification import Notification
from app.models.policy import Policy
from app.services import audit_service, billing, document_service, notification_service

logger = logging.getLogger(__name__)

_OPEN_INSTALLMENTS = frozenset(
    {
        PremiumScheduleStatus.upcoming,
        PremiumScheduleStatus.due,
        PremiumScheduleStatus.overdue,
    }
)


@dataclass(frozen=True)
class OverdueSweepResult:
    marked_overdue: int
    notifications: int
    lapsed_policies: int
    failed: int = 0


@dataclass(frozen=True)
class CleanupResult:
    temp_deleted: int
    orphan_deleted: int


async def _paid_totals(db: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, Decimal]:
    rows = await db.execute(
        select(Payment.schedule_id, func.sum(Payment.amount))
        .where(Payment.schedule_id.in_(ids), Payment.status == PaymentStatus.completed)
        .group_by(Payment.schedule_id)
    )
    return {sid: Decimal(total) for sid, total in rows if sid is not None}


async def check_overdue_premiums(
    db: AsyncSession, *, today: date | None = None
) -> OverdueSweepResult:
    """Mark past-due installments, notify customers, and lapse stale policies."""
    today = today or business_today()
    marked = 0
    notified = 0
    pending_emails: list[uuid.UUID] = []

    # Locked until the commit below: a payment either lands first and is counted,
    # or waits for the sweep. Ordered so overlapping sweeps can't deadlock.
    schedules = await db.stream_scalars(
        select(PremiumSchedule)
        .where(
            PremiumSchedule.due_date <= today,
            PremiumSchedule.status.in_(_OPEN_INSTALLMENTS),
        )
        .order_by(PremiumSchedule.id)
        .with_for_update()
        .execution_options(populate_existing=True, yield_per=500)
    )

    failed = 0
    blocked: set[uuid.UUID] = set()
    async for batch in schedules.partitions(500):
        # Read balances after fetching (and locking) this batch, so any payment
        # we waited for is visible. Isolate a bad aggregate like a bad installment.
        try:
            async with db.begin_nested():
                totals = await _paid_totals(db, [row.id for row in batch])
                targets = await _notice_targets(
                    db,
                    [
                        row
                        for row in batch
                        if row.due_date < today and row.status != PremiumScheduleStatus.overdue
                    ],
                )
        except Exception as exc:
            if _disconnected(exc):
                raise
            totals = None
            targets = None

        for schedule in batch:
            # Rollback expires modified ORM attributes, including primary keys.
            schedule_id, policy_id = schedule.id, schedule.policy_id
            try:
                async with db.begin_nested():
                    paid = (
                        totals.get(schedule_id, billing.ZERO)
                        if totals is not None
                        else await billing.paid_to_date(db, schedule_id)
                    )
                    new_status = billing.resolve_schedule_status(
                        amount_due=schedule.amount_due,
                        amount_paid=paid,
                        due_date=schedule.due_date,
                        today=today,
                        current=schedule.status,
                    )
                    if new_status == schedule.status:
                        continue
                    schedule.status = new_status
                    if new_status != PremiumScheduleStatus.overdue:
                        continue
                    balance = billing.outstanding_balance(schedule.amount_due, paid)
                    recipients = (
                        targets
                        if targets is not None
                        else await _notice_targets(db, [schedule])
                    )
                    nid = await _notify_payment_overdue(
                        db, schedule, balance, recipients.get(schedule_id)
                    )
            except Exception as exc:
                if _disconnected(exc):
                    raise
                logger.error(
                    "Overdue sweep failed for installment %s (%s)",
                    schedule_id,
                    type(exc).__name__,
                )
                failed += 1
                blocked.add(policy_id)
                continue

            marked += 1
            if nid is not None:
                pending_emails.append(nid)
                notified += 1

    lapsed, lapse_emails, lapse_failed = await _lapse_policies_past_grace(
        db, today=today, blocked=blocked
    )
    pending_emails.extend(lapse_emails)
    await db.commit()
    # Email only after commit so the worker can load the rows.
    for notification_id in pending_emails:
        notification_service.queue_email(notification_id)
    return OverdueSweepResult(
        marked_overdue=marked,
        notifications=notified,
        lapsed_policies=lapsed,
        failed=failed + lapse_failed,
    )


def _disconnected(exc: Exception) -> bool:
    return isinstance(exc, (ConnectionError, DisconnectionError)) or (
        isinstance(exc, DBAPIError) and exc.connection_invalidated
    )


async def _notice_targets(
    db: AsyncSession, schedules: list[PremiumSchedule]
) -> dict[uuid.UUID, tuple[uuid.UUID, str]]:
    """Resolve recipients in bulk, excluding notices already sent to that user."""
    if not schedules:
        return {}
    policies = await db.execute(
        select(Policy.id, Policy.customer_id, Policy.policy_number).where(
            Policy.id.in_({row.policy_id for row in schedules})
        )
    )
    by_policy = {pid: (cid, number) for pid, cid, number in policies}
    customers = await db.execute(
        select(Customer.id, Customer.user_id).where(
            Customer.id.in_({cid for cid, _ in by_policy.values()})
        )
    )
    users = {cid: uid for cid, uid in customers}
    targets = {}
    for row in schedules:
        if row.policy_id in by_policy:
            cid, number = by_policy[row.policy_id]
            if (uid := users.get(cid)) is not None:
                targets[row.id] = (uid, number)

    existing = await db.stream(
        select(Notification.related_entity_id, Notification.user_id)
        .where(
            Notification.type == NotificationType.payment_overdue,
            Notification.related_entity_id.in_(list(targets)),
        )
        .execution_options(yield_per=500)
    )
    async for sid, uid in existing:
        if sid in targets and targets[sid][0] == uid:
            del targets[sid]
    return targets


async def _notify_payment_overdue(
    db: AsyncSession,
    schedule: PremiumSchedule,
    balance: Decimal,
    target: tuple[uuid.UUID, str] | None,
) -> uuid.UUID | None:
    """Write one in-app notification when an installment first becomes overdue."""
    if target is None:
        return None
    user_id, number = target
    label = (
        "remaining premium balance" if balance < schedule.amount_due else "premium installment"
    )
    notification = await notification_service.emit(
        db,
        user_id=user_id,
        notification_type=NotificationType.payment_overdue,
        title="Premium payment overdue",
        body=(
            f"Your {label} of ${balance:,.2f} for "
            f"policy {number} was due {schedule.due_date.isoformat()} "
            f"and remains unpaid. Please contact your agent to avoid a lapse."
        ),
        related_entity_type="premium_schedule",
        related_entity_id=schedule.id,
    )
    return notification.id


async def _lapse_policies_past_grace(
    db: AsyncSession, *, today: date, blocked: set[uuid.UUID]
) -> tuple[int, list[uuid.UUID], int]:
    """Lapse active policies whose oldest unpaid installment is past the grace window."""
    cutoff = today - timedelta(days=settings.PREMIUM_LAPSE_DAYS)
    # Skip policies that cannot lapse. Recheck balances in batches and
    # lock each policy inside its own savepoint as before.
    candidates = select(PremiumSchedule.policy_id).where(
        PremiumSchedule.status.in_(_OPEN_INSTALLMENTS),
        PremiumSchedule.due_date <= cutoff,
    )
    active = await db.stream_scalars(
        select(Policy)
        .where(Policy.status == PolicyStatus.active, Policy.id.in_(candidates))
        .order_by(Policy.id)
        .execution_options(yield_per=500)
    )
    lapsed = 0
    emails: list[uuid.UUID] = []
    failed = 0
    async for batch in active.partitions(500):
        ids = [p.id for p in batch if p.id not in blocked]
        if not ids:
            continue
        try:
            async with db.begin_nested():
                balances = await _lapse_balances(db, ids, cutoff)
        except Exception as exc:
            if _disconnected(exc):
                raise
            balances = None

        for policy in batch:
            policy_id = policy.id
            if policy_id in blocked:
                continue
            try:
                async with db.begin_nested():
                    if balances is None:
                        current = await _lapse_balances(db, [policy_id], cutoff)
                    else:
                        current = balances
                    if policy_id not in current:
                        continue
                    pending = await _lapse_if_unpaid(db, policy, *current[policy_id])
            except Exception as exc:
                if _disconnected(exc):
                    raise
                logger.error(
                    "Lapse sweep failed for policy %s (%s)", policy_id, type(exc).__name__
                )
                failed += 1
                continue

            if pending is not None:
                emails.extend(pending)
                lapsed += 1
                logger.info("Lapsed policy %s for non-payment", policy_id)
    return lapsed, emails, failed


async def _lapse_balances(
    db: AsyncSession, policy_ids: list[uuid.UUID], cutoff: date
) -> dict[uuid.UUID, tuple[PremiumSchedule, Decimal]]:
    # Keep only the first eligible installment per policy and independently
    # recheck completed payments after the installment pass.
    rows = await db.stream_scalars(
        select(PremiumSchedule)
        .where(
            PremiumSchedule.policy_id.in_(policy_ids),
            PremiumSchedule.status.in_(_OPEN_INSTALLMENTS),
            PremiumSchedule.due_date <= cutoff,
        )
        .order_by(PremiumSchedule.due_date.asc())
        .execution_options(yield_per=500)
    )
    oldest: dict[uuid.UUID, PremiumSchedule] = {}
    async for row in rows:
        oldest.setdefault(row.policy_id, row)
    totals = await _paid_totals(db, [row.id for row in oldest.values()])
    return {pid: (row, totals.get(row.id, billing.ZERO)) for pid, row in oldest.items()}


async def _lapse_if_unpaid(
    db: AsyncSession, policy: Policy, oldest_unpaid: PremiumSchedule, paid: Decimal
) -> list[uuid.UUID] | None:
    if billing.outstanding_balance(oldest_unpaid.amount_due, paid) <= billing.ZERO:
        return None

    # Cancelled, or lapsed by an overlapping sweep, since the list was read?
    locked = await db.scalar(
        select(Policy)
        .where(Policy.id == policy.id, Policy.status == PolicyStatus.active)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        return None

    policy.status = PolicyStatus.lapsed
    policy.cancellation_reason = (
        f"Non-payment: installment due {oldest_unpaid.due_date.isoformat()} "
        f"unpaid for {settings.PREMIUM_LAPSE_DAYS}+ days."
    )
    policy.cancelled_at = datetime.now(UTC)
    await audit_service.record(
        db,
        action="policy.status_changed",
        entity_type="policy",
        entity_id=policy.id,
        old_value={"status": PolicyStatus.active.value},
        new_value={"status": policy.status.value, "reason": policy.cancellation_reason},
    )
    return await _notify_policy_lapsed(db, policy)


async def _notify_policy_lapsed(db: AsyncSession, policy: Policy) -> list[uuid.UUID]:
    notification = await notification_service.notify_customer(
        db,
        policy.customer_id,
        notification_type=NotificationType.policy_lapsed,
        title="Policy lapsed for non-payment",
        body=(
            f"Policy {policy.policy_number} has lapsed because a premium "
            f"installment remained unpaid past the "
            f"{settings.PREMIUM_LAPSE_DAYS}-day grace period. Contact your "
            f"agent within 30 days to request reinstatement."
        ),
        related_entity_type="policy",
        related_entity_id=policy.id,
    )
    emails = await notification_service.notify_staff(
        db,
        assigned_id=policy.agent_id,
        assigned_role=UserRole.agent,
        include_manager=True,
        customer_notice=notification,
        notification_type=NotificationType.policy_lapsed,
        title="Policy lapsed for non-payment",
        body=f"Policy {policy.policy_number} has lapsed for non-payment.",
        related_entity_type="policy",
        related_entity_id=policy.id,
    )
    if notification:
        emails.append(notification.id)
    return emails


async def cleanup_idempotency_keys(db: AsyncSession) -> None:
    expired = (
        select(IdempotencyKey.created_id)
        .where(IdempotencyKey.created_at < datetime.now(UTC) - timedelta(days=7))
        .order_by(IdempotencyKey.created_at)
        .limit(10000)
        .with_for_update(skip_locked=True)
    )
    await db.execute(delete(IdempotencyKey).where(IdempotencyKey.created_id.in_(expired)))
    await db.commit()


async def cleanup_storage(db: AsyncSession) -> CleanupResult:
    """Purge aged temp uploads and objects with no matching documents row."""
    now = datetime.now(UTC)
    temp_cutoff = now - timedelta(hours=24)
    orphan_cutoff = now - timedelta(minutes=settings.ORPHAN_OBJECT_GRACE_MINUTES)

    temp_deleted = await _purge_aged_objects(Bucket.temp_uploads.value, temp_cutoff)

    orphan_deleted = 0
    for bucket in (
        Bucket.policy_documents,
        Bucket.claim_documents,
        Bucket.customer_documents,
    ):
        stale = {
            obj.key
            for obj in await storage.list_objects(bucket.value)
            if _is_older_than(obj.last_modified, orphan_cutoff)
        }
        if not stale:
            continue
        # Subtract registered objects without retaining the entire document table.
        registered_keys = await db.stream_scalars(
            select(Document.storage_key)
            .where(Document.storage_bucket == bucket.value)
            .execution_options(yield_per=500)
        )
        async for key in registered_keys:
            stale.discard(key)
        # Bound the number of transaction locks held during storage I/O.
        for batch in batched(sorted(stale), 500):
            for key in batch:
                await document_service.lock_upload(db, bucket.value, key)
            registered = await db.scalars(
                select(Document.storage_key).where(
                    Document.storage_bucket == bucket.value, Document.storage_key.in_(batch)
                )
            )
            known = set(registered)
            orphans = [key for key in batch if key not in known]
            if orphans:
                failed = await storage.remove_objects(bucket.value, orphans)
                removed = len(orphans) - len(failed)
                orphan_deleted += removed
                logger.info("Removed %d orphaned object(s) from %s", removed, bucket.value)
            await db.commit()

    return CleanupResult(temp_deleted=temp_deleted, orphan_deleted=orphan_deleted)


async def _purge_aged_objects(bucket: str, cutoff: datetime) -> int:
    stale = [
        obj.key
        for obj in await storage.list_objects(bucket)
        if _is_older_than(obj.last_modified, cutoff)
    ]
    if not stale:
        return 0
    failed = await storage.remove_objects(bucket, stale)
    return len(stale) - len(failed)


def _is_older_than(modified: datetime | None, cutoff: datetime) -> bool:
    if modified is None:
        return False
    if modified.tzinfo is None:
        modified = modified.replace(tzinfo=UTC)
    return modified < cutoff
