"""In-app notifications: persist first, email second.

The timeline decision for Phase 4: write the row synchronously in the service
layer so the bell is always correct, and hand email off to Celery. A dropped
broker message must never lose a user-visible notification.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ForbiddenError, NotFoundError
from app.models.customer import Customer
from app.models.enums import NotificationType, UserRole
from app.models.notification import Notification
from app.models.user import User
from app.schemas.notification import NotificationRead

logger = logging.getLogger(__name__)


async def emit(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    notification_type: NotificationType,
    title: str,
    body: str,
    related_entity_type: str | None = None,
    related_entity_id: uuid.UUID | None = None,
) -> Notification:
    """Persist an in-app notification. Caller commits, then ``queue_email``."""
    now = datetime.now(UTC) if settings.EMAIL_NOTIFICATIONS_ENABLED else None
    notification = Notification(
        email_requested_at=now,
        email_next_attempt_at=now + timedelta(minutes=3) if now else None,
        user_id=user_id,
        type=notification_type,
        title=title,
        body=body,
        related_entity_type=related_entity_type,
        related_entity_id=related_entity_id,
    )
    db.add(notification)
    await db.flush()
    await db.refresh(notification)
    return notification


def queue_email(notification_id: uuid.UUID) -> None:
    """Enqueue email delivery after the surrounding transaction has committed."""
    if not settings.EMAIL_NOTIFICATIONS_ENABLED:
        return
    from app.workers import tasks as worker_tasks

    worker_tasks.enqueue(
        worker_tasks.send_notification_email,
        str(notification_id),
        description=f"email for notification {notification_id}",
    )


async def emit_and_queue(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    notification_type: NotificationType,
    title: str,
    body: str,
    related_entity_type: str | None = None,
    related_entity_id: uuid.UUID | None = None,
) -> Notification:
    """Write the row, commit is caller's job — queue email after commit yourself.

    Prefer the two-step ``emit`` + commit + ``queue_email`` pattern. This helper
    only exists for call sites that already committed and open a short session.
    """
    return await emit(
        db,
        user_id=user_id,
        notification_type=notification_type,
        title=title,
        body=body,
        related_entity_type=related_entity_type,
        related_entity_id=related_entity_id,
    )


async def notify_staff(
    db: AsyncSession,
    *,
    assigned_id: uuid.UUID | None,
    assigned_role: UserRole,
    include_manager: bool = False,
    customer_notice: Notification | None = None,
    notification_type: NotificationType,
    title: str,
    body: str,
    related_entity_type: str,
    related_entity_id: uuid.UUID,
) -> list[uuid.UUID]:
    """Return staff notification IDs for email delivery after commit."""
    active = select(User.id).where(User.is_active.is_(True))
    recipients: set[uuid.UUID] = set()
    if assigned_id is not None:
        allowed = {assigned_role, UserRole.manager, UserRole.super_admin}
        assigned = active.where(User.id == assigned_id, User.role.in_(allowed))
        recipients.update((await db.scalars(assigned)).all())
    if include_manager:
        manager = (
            active.where(User.role == UserRole.manager)
            .order_by(User.last_name, User.first_name, User.id)
            .limit(1)
        )
        recipients.update((await db.scalars(manager)).all())
    if customer_notice:
        recipients.discard(customer_notice.user_id)

    emails = []
    for user_id in recipients:
        notice = await emit(
            db,
            user_id=user_id,
            notification_type=notification_type,
            title=title,
            body=body,
            related_entity_type=related_entity_type,
            related_entity_id=related_entity_id,
        )
        emails.append(notice.id)
    return emails


async def user_id_for_customer(
    db: AsyncSession, customer_id: uuid.UUID
) -> uuid.UUID | None:
    return await db.scalar(select(Customer.user_id).where(Customer.id == customer_id))


async def notify_customer(
    db: AsyncSession,
    customer_id: uuid.UUID,
    *,
    notification_type: NotificationType,
    title: str,
    body: str,
    related_entity_type: str | None = None,
    related_entity_id: uuid.UUID | None = None,
) -> Notification | None:
    """Emit a notification to the user account behind a customer profile."""
    user_id = await user_id_for_customer(db, customer_id)
    if user_id is None:
        logger.warning("No user for customer %s; skipping notification", customer_id)
        return None
    return await emit(
        db,
        user_id=user_id,
        notification_type=notification_type,
        title=title,
        body=body,
        related_entity_type=related_entity_type,
        related_entity_id=related_entity_id,
    )


# --------------------------------------------------------------------------- #
# Read API
# --------------------------------------------------------------------------- #
async def list_notifications(
    db: AsyncSession,
    actor: User,
    *,
    unread_only: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[NotificationRead], int]:
    stmt = select(Notification).where(Notification.user_id == actor.id)
    count_stmt = select(func.count(Notification.id)).where(
        Notification.user_id == actor.id
    )
    if unread_only:
        stmt = stmt.where(Notification.is_read.is_(False))
        count_stmt = count_stmt.where(Notification.is_read.is_(False))

    total = int(await db.scalar(count_stmt) or 0)
    rows = list(
        (
            await db.scalars(
                stmt.order_by(Notification.created_at.desc(), Notification.id.desc())
                .limit(limit)
                .offset(offset)
            )
        ).all()
    )
    return [NotificationRead.model_validate(n) for n in rows], total


async def unread_count(db: AsyncSession, actor: User) -> int:
    count = await db.scalar(
        select(func.count(Notification.id)).where(
            Notification.user_id == actor.id,
            Notification.is_read.is_(False),
        )
    )
    return int(count or 0)


async def mark_read(
    db: AsyncSession, notification_id: uuid.UUID, actor: User
) -> Notification:
    notification = await db.scalar(
        select(Notification).where(Notification.id == notification_id)
    )
    if notification is None:
        raise NotFoundError("Notification not found.", code="NOTIFICATION_NOT_FOUND")
    if notification.user_id != actor.id:
        raise ForbiddenError("You do not have access to this notification.")
    notification.is_read = True
    await db.commit()
    await db.refresh(notification)
    return notification


async def mark_all_read(db: AsyncSession, actor: User) -> int:
    # An UPDATE always yields a CursorResult, which is what carries rowcount.
    result = cast(
        CursorResult[Any],
        await db.execute(
            update(Notification)
            .where(Notification.user_id == actor.id, Notification.is_read.is_(False))
            .values(is_read=True)
        ),
    )
    await db.commit()
    return int(result.rowcount or 0)


async def get_notification(db: AsyncSession, notification_id: uuid.UUID) -> Notification:
    notification = await db.scalar(
        select(Notification)
        .where(Notification.id == notification_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if notification is None:
        raise NotFoundError("Notification not found.", code="NOTIFICATION_NOT_FOUND")
    return notification


MAX_ATTEMPTS = 5
MAX_AGE = timedelta(hours=24)


async def deliver_email(db: AsyncSession, notification_id: uuid.UUID) -> bool:
    if not settings.EMAIL_NOTIFICATIONS_ENABLED:
        return False
    notification = await get_notification(db, notification_id)
    return await _deliver_locked(db, notification)


async def _deliver_locked(db: AsyncSession, notification: Notification) -> bool:
    from app.services import email_service

    if notification.sent_via_email:
        return True
    now = datetime.now(UTC)
    requested = notification.email_requested_at
    # Rows written by the previous version have no request time. A task that names
    # one still delivers it; only the sweep leaves them alone.
    if (
        requested is not None and requested <= now - MAX_AGE
    ) or notification.email_attempts >= MAX_ATTEMPTS:
        return False
    due = notification.email_next_attempt_at
    if notification.email_attempts and due and due > now:
        return False

    # Reserve the attempt across the commit gap, even if SMTP or the worker dies.
    notification_id = notification.id
    attempt = notification.email_attempts + 1
    notification.email_attempts = attempt
    notification.email_next_attempt_at = now + timedelta(minutes=5 * 3 ** (attempt - 1))
    await db.commit()

    notification = await get_notification(db, notification_id)
    if notification.sent_via_email or notification.email_attempts != attempt:
        return notification.sent_via_email
    if requested is not None and requested <= datetime.now(UTC) - MAX_AGE:
        return False
    user = await db.scalar(select(User).where(User.id == notification.user_id))
    if user is None or not user.email:
        logger.warning("No email for user %s", notification.user_id)
        await db.rollback()
        return False

    sent = await email_service.send_email(
        to=user.email,
        subject=notification.title or "InsureCo notification",
        body=notification.body or "",
        message_id=f"<notification-{notification_id}@{settings.MAIL_FROM.rpartition('@')[2]}>",
    )
    if sent:
        notification.sent_via_email = True
        await db.commit()
    else:
        await db.rollback()
    return sent


async def sweep_emails(db: AsyncSession) -> int:
    """Recover missed publishes and failed sends within the solo worker budget."""
    if not settings.EMAIL_NOTIFICATIONS_ENABLED:
        return 0
    sent = 0
    budget = asyncio.timeout(15)
    try:
        async with budget:
            for _ in range(20):
                now = datetime.now(UTC)
                notification = await db.scalar(
                    select(Notification)
                    .where(
                        Notification.sent_via_email.is_(False),
                        Notification.email_requested_at.is_not(None),
                        Notification.email_requested_at > now - MAX_AGE,
                        # Bound the index scan even as expired requests accumulate.
                        Notification.email_next_attempt_at > now - MAX_AGE,
                        Notification.email_next_attempt_at <= now,
                        Notification.email_attempts < MAX_ATTEMPTS,
                    )
                    .order_by(Notification.email_next_attempt_at)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                    .execution_options(populate_existing=True)
                )
                if notification is None:
                    break
                sent += await _deliver_locked(db, notification)
    except TimeoutError:
        if not budget.expired():
            raise
        logger.warning("Notification email sweep reached its time limit")
        await db.rollback()
    return sent
