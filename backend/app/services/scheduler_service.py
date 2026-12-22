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

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, DisconnectionError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import storage
from app.core.config import settings
from app.core.dates import business_today
from app.core.storage import Bucket
from app.models.billing import PremiumSchedule
from app.models.document import Document
from app.models.enums import (
    NotificationType,
    PolicyStatus,
    PremiumScheduleStatus,
    UserRole,
)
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
    schedules = list(
        (
            await db.scalars(
                select(PremiumSchedule)
                .where(
                    PremiumSchedule.due_date <= today,
                    PremiumSchedule.status.in_(
                        [
                            PremiumScheduleStatus.upcoming,
                            PremiumScheduleStatus.due,
                            PremiumScheduleStatus.overdue,
                        ]
                    ),
                )
                .order_by(PremiumSchedule.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
    )

    failed = 0
    blocked: set[uuid.UUID] = set()
    for schedule in schedules:
        # Rollback expires modified ORM attributes, including primary keys.
        schedule_id, policy_id = schedule.id, schedule.policy_id
        try:
            async with db.begin_nested():
                paid = await billing.paid_to_date(db, schedule_id)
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
                nid = await _notify_payment_overdue(db, schedule, balance)
        except Exception as exc:
            if _disconnected(exc):
                raise
            logger.error(
                "Overdue sweep failed for installment %s (%s)", schedule_id, type(exc).__name__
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


async def _notify_payment_overdue(
    db: AsyncSession, schedule: PremiumSchedule, balance: Decimal
) -> uuid.UUID | None:
    """Write one in-app notification when an installment first becomes overdue."""
    policy = await db.scalar(select(Policy).where(Policy.id == schedule.policy_id))
    if policy is None:
        return None

    user_id = await notification_service.user_id_for_customer(db, policy.customer_id)
    if user_id is None:
        return None

    # Avoid spamming if the job is re-run after a partial failure.
    already = await db.scalar(
        select(Notification.id).where(
            Notification.user_id == user_id,
            Notification.type == NotificationType.payment_overdue,
            Notification.related_entity_id == schedule.id,
        )
    )
    if already is not None:
        return None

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
            f"policy {policy.policy_number} was due {schedule.due_date.isoformat()} "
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
    active = list(
        (
            await db.scalars(
                select(Policy)
                .where(Policy.status == PolicyStatus.active)
                .order_by(Policy.id)
            )
        ).all()
    )
    lapsed = 0
    emails: list[uuid.UUID] = []
    failed = 0
    for policy in active:
        policy_id = policy.id
        if policy_id in blocked:
            continue
        try:
            async with db.begin_nested():
                pending = await _lapse_if_unpaid(db, policy, cutoff)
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


async def _lapse_if_unpaid(
    db: AsyncSession, policy: Policy, cutoff: date
) -> list[uuid.UUID] | None:
    oldest_unpaid = await db.scalar(
        select(PremiumSchedule)
        .where(
            PremiumSchedule.policy_id == policy.id,
            PremiumSchedule.status.in_(list(_OPEN_INSTALLMENTS)),
            PremiumSchedule.due_date <= cutoff,
        )
        .order_by(PremiumSchedule.due_date.asc())
        .limit(1)
    )
    if oldest_unpaid is None:
        return None
    # Confirm there is still a real balance — a status drift shouldn't lapse anyone.
    paid = await billing.paid_to_date(db, oldest_unpaid.id)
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


async def cleanup_storage(db: AsyncSession) -> CleanupResult:
    """Purge aged temp uploads and objects with no matching documents row."""
    now = datetime.now(UTC)
    temp_cutoff = now - timedelta(hours=24)
    orphan_cutoff = now - timedelta(minutes=settings.ORPHAN_OBJECT_GRACE_MINUTES)

    temp_deleted = await _purge_aged_objects(Bucket.temp_uploads.value, temp_cutoff)

    rows = await db.execute(select(Document.storage_bucket, Document.storage_key))
    known_keys = {(bucket, key) for bucket, key in rows.all()}

    orphan_deleted = 0
    for bucket in (
        Bucket.policy_documents,
        Bucket.claim_documents,
        Bucket.customer_documents,
    ):
        stale = [
            obj.key
            for obj in await storage.list_objects(bucket.value)
            if (bucket.value, obj.key) not in known_keys
            and _is_older_than(obj.last_modified, orphan_cutoff)
        ]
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
                logger.info(
                    "Removed %d orphaned object(s) from %s", removed, bucket.value
                )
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
