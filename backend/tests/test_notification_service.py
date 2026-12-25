"""notification_service: write, read, mark-read and email delivery.

Ownership is the security rule here: a user only ever sees or changes their
own rows. Runs against ``MemoryDB`` so the WHERE clauses are evaluated.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from app.core.exceptions import ForbiddenError, NotFoundError
from app.models.customer import Customer
from app.models.enums import NotificationType, UserRole
from app.models.notification import Notification
from app.services import email_service, notification_service
from app.workers import tasks as worker_tasks
from tests.memory_db import MemoryDB
from tests.test_claim_access import make_user

BASE = datetime(2026, 12, 1, tzinfo=UTC)


def make_note(
    user_id: uuid.UUID,
    *,
    is_read: bool = False,
    minutes: int = 0,
    sent: bool = False,
    title: str | None = "Hello",
    body: str | None = "Body",
) -> Notification:
    return Notification(
        id=uuid.uuid4(),
        user_id=user_id,
        type=NotificationType.general,
        title=title,
        body=body,
        is_read=is_read,
        sent_via_email=sent,
        email_requested_at=datetime.now(UTC),
        email_attempts=0,
        created_at=BASE + timedelta(minutes=minutes),
        updated_at=BASE,
    )


# --------------------------------------------------------------------------- #
# write side                                                                   #
# --------------------------------------------------------------------------- #
async def test_emit_persists_and_flushes_without_committing() -> None:
    db = MemoryDB()
    uid, rid = uuid.uuid4(), uuid.uuid4()
    note = await notification_service.emit(
        db,
        user_id=uid,
        notification_type=NotificationType.claim_status_changed,
        title="Claim update",
        body="Your claim moved.",
        related_entity_type="claim",
        related_entity_id=rid,
    )
    assert note.email_requested_at is not None
    assert note.email_next_attempt_at > note.email_requested_at
    assert db.added_of(Notification) == [note]
    assert note.id is not None and note.user_id == uid
    assert note.related_entity_type == "claim" and note.related_entity_id == rid
    assert db.flushes == 1 and db.commits == 0


async def test_emit_and_queue_is_emit() -> None:
    db = MemoryDB()
    note = await notification_service.emit_and_queue(
        db,
        user_id=uuid.uuid4(),
        notification_type=NotificationType.general,
        title="t",
        body="b",
    )
    assert db.added_of(Notification) == [note] and db.commits == 0


async def test_notify_customer_targets_the_customers_login() -> None:
    cust = Customer(id=uuid.uuid4(), user_id=uuid.uuid4(), date_of_birth=date(1990, 1, 1))
    db = MemoryDB(cust)
    note = await notification_service.notify_customer(
        db,
        cust.id,
        notification_type=NotificationType.payment_received,
        title="Thanks",
        body="Payment received",
    )
    assert note is not None and note.user_id == cust.user_id
    assert await notification_service.user_id_for_customer(db, cust.id) == cust.user_id


async def test_notify_unknown_customer_is_a_quiet_no_op() -> None:
    db = MemoryDB()
    note = await notification_service.notify_customer(
        db, uuid.uuid4(), notification_type=NotificationType.general, title="t", body="b"
    )
    assert note is None and db.added == []


def test_queue_email_hands_off_to_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, tuple, dict]] = []

    def fake_enqueue(task, *args, **kwargs):
        calls.append((task, args, kwargs))
        return True

    monkeypatch.setattr(worker_tasks, "enqueue", fake_enqueue)
    nid = uuid.uuid4()
    notification_service.queue_email(nid)
    [(task, args, kwargs)] = calls
    assert task is worker_tasks.send_notification_email
    assert args == (str(nid),) and str(nid) in kwargs["description"]


# --------------------------------------------------------------------------- #
# read side and ownership                                                      #
# --------------------------------------------------------------------------- #
def _inbox() -> tuple[MemoryDB, Any, Any]:
    me, other = make_user(UserRole.customer), make_user(UserRole.agent)
    db = MemoryDB(
        make_note(me.id, minutes=1),
        make_note(me.id, minutes=2, is_read=True),
        make_note(me.id, minutes=3),
        make_note(other.id, minutes=4),
    )
    return db, me, other


async def test_list_shows_only_my_notifications_newest_first() -> None:
    db, me, _ = _inbox()
    rows, total = await notification_service.list_notifications(db, me)
    assert total == 3 and len(rows) == 3
    assert [r.created_at for r in rows] == sorted((r.created_at for r in rows), reverse=True)


async def test_list_unread_only_and_paging() -> None:
    db, me, _ = _inbox()
    rows, total = await notification_service.list_notifications(db, me, unread_only=True)
    assert total == 2 and all(not r.is_read for r in rows)
    rows, total = await notification_service.list_notifications(db, me, limit=1, offset=1)
    assert total == 3 and len(rows) == 1 and rows[0].is_read


async def test_unread_count_is_per_user() -> None:
    db, me, other = _inbox()
    assert await notification_service.unread_count(db, me) == 2
    assert await notification_service.unread_count(db, other) == 1
    assert await notification_service.unread_count(db, make_user(UserRole.manager)) == 0


async def test_mark_read_own_notification() -> None:
    me = make_user(UserRole.customer)
    note = make_note(me.id)
    db = MemoryDB(note)
    assert await notification_service.mark_read(db, note.id, me) is note
    assert note.is_read is True and db.commits == 1


async def test_cannot_mark_someone_elses_notification() -> None:
    owner, intruder = make_user(UserRole.customer), make_user(UserRole.customer)
    note = make_note(owner.id)
    db = MemoryDB(note)
    with pytest.raises(ForbiddenError):
        await notification_service.mark_read(db, note.id, intruder)
    assert note.is_read is False and db.commits == 0


async def test_mark_unknown_notification_is_404() -> None:
    with pytest.raises(NotFoundError) as exc:
        await notification_service.mark_read(
            MemoryDB(), uuid.uuid4(), make_user(UserRole.customer)
        )
    assert exc.value.code == "NOTIFICATION_NOT_FOUND"


async def test_mark_all_read_touches_only_my_unread_rows() -> None:
    db, me, other = _inbox()
    assert await notification_service.mark_all_read(db, me) == 2
    mine = [n for n in db.rows(Notification) if n.user_id == me.id]
    theirs = [n for n in db.rows(Notification) if n.user_id == other.id]
    assert all(n.is_read for n in mine)
    assert [n.is_read for n in theirs] == [False]
    assert db.commits == 1
    assert await notification_service.mark_all_read(db, me) == 0


async def test_get_notification_404() -> None:
    with pytest.raises(NotFoundError):
        await notification_service.get_notification(MemoryDB(), uuid.uuid4())


# --------------------------------------------------------------------------- #
# deliver_email                                                                #
# --------------------------------------------------------------------------- #
class Mailer:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.sent: list[dict[str, str]] = []
        self.ids: list[str] = []

    async def send_email(
        self, *, to: str, subject: str, body: str, message_id: str
    ) -> bool:
        self.ids.append(message_id)
        self.sent.append({"to": to, "subject": subject, "body": body})
        return self.ok


@pytest.fixture
def mailer(monkeypatch: pytest.MonkeyPatch) -> Mailer:
    box = Mailer()
    monkeypatch.setattr(email_service, "send_email", box.send_email)
    return box


async def test_deliver_sends_once_and_marks_sent(mailer: Mailer) -> None:
    user = make_user(UserRole.customer)
    note = make_note(user.id, title="Claim paid", body="We paid $10.")
    db = MemoryDB(user, note)
    assert await notification_service.deliver_email(db, note.id) is True
    assert mailer.sent == [{"to": user.email, "subject": "Claim paid", "body": "We paid $10."}]
    assert note.sent_via_email is True and db.commits == 2
    # Idempotent: a retried task does not send again.
    assert await notification_service.deliver_email(db, note.id) is True
    assert len(mailer.sent) == 1


async def test_deliver_uses_fallback_subject_and_empty_body(mailer: Mailer) -> None:
    user = make_user(UserRole.customer)
    note = make_note(user.id, title=None, body=None)
    await notification_service.deliver_email(MemoryDB(user, note), note.id)
    assert mailer.sent[0]["subject"] == "InsureCo notification"
    assert mailer.sent[0]["body"] == ""


async def test_deliver_without_recipient_is_false(mailer: Mailer) -> None:
    note = make_note(uuid.uuid4())
    db = MemoryDB(note)
    assert await notification_service.deliver_email(db, note.id) is False
    assert mailer.sent == [] and note.sent_via_email is False


async def test_failed_send_is_not_marked_sent(mailer: Mailer) -> None:
    mailer.ok = False
    user = make_user(UserRole.customer)
    note = make_note(user.id)
    db = MemoryDB(user, note)
    assert await notification_service.deliver_email(db, note.id) is False
    assert note.sent_via_email is False and db.commits == 1
    assert note.email_attempts == 1
    assert not await notification_service.deliver_email(db, note.id)
    assert len(mailer.sent) == 1
    note.email_next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    mailer.ok = True
    assert await notification_service.deliver_email(db, note.id)
    assert mailer.ids == [f"<notification-{note.id}@insureco.com>"] * 2


async def test_disabled_email(monkeypatch: pytest.MonkeyPatch, mailer: Mailer) -> None:
    monkeypatch.setattr(email_service.settings, "EMAIL_NOTIFICATIONS_ENABLED", False)
    user = make_user(UserRole.customer)
    note = make_note(user.id)
    db = MemoryDB(user, note)
    new = await notification_service.emit(
        db, user_id=user.id, notification_type=NotificationType.general, title="T", body="B"
    )
    assert new.email_requested_at is None
    assert not await notification_service.deliver_email(db, note.id)
    assert await notification_service.sweep_emails(db) == 0
    assert note.email_attempts == 0 and not mailer.sent


async def test_task_queued_by_the_previous_version_is_still_delivered(mailer: Mailer) -> None:
    user = make_user(UserRole.customer)
    note = make_note(user.id)
    note.email_requested_at = None
    assert await notification_service.deliver_email(MemoryDB(user, note), note.id)
    assert len(mailer.sent) == 1


async def test_skip_stale_and_exhausted(mailer: Mailer) -> None:
    user = make_user(UserRole.customer)
    note = make_note(user.id)
    db = MemoryDB(user, note)
    note.email_requested_at = datetime.now(UTC) - timedelta(days=1)
    assert not await notification_service.deliver_email(db, note.id)
    note.email_requested_at = datetime.now(UTC)
    note.email_attempts = 5
    assert not await notification_service.deliver_email(db, note.id)
    assert db.commits == 0 and not mailer.sent
