"""Nightly sweeps (scheduler_service): overdue premiums, lapses, storage cleanup.

``check_overdue_premiums`` runs against ``MemoryDB`` with the real
notification_service, so the "notify once" lookup and the lapse query evaluate
real WHERE clauses. Payments are supplied through a patched ``paid_to_date``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.exc import DBAPIError

from app.core import storage
from app.core.config import settings
from app.core.storage import Bucket, StoredObject
from app.models.audit import AuditLog
from app.models.billing import PremiumSchedule
from app.models.customer import Customer
from app.models.enums import (
    NotificationType,
    PaymentFrequency,
    PolicyStatus,
    PolicyType,
    PremiumScheduleStatus,
    UserRole,
)
from app.models.notification import Notification
from app.models.policy import Policy
from app.services import billing, notification_service, policy_service, scheduler_service
from tests.memory_db import MemoryDB
from tests.test_claim_access import make_user

TODAY = date(2026, 12, 9)
GRACE = settings.PREMIUM_LAPSE_DAYS


class Ledger:
    def __init__(self) -> None:
        self.paid: dict[uuid.UUID, Decimal] = {}
        self.queued: list[uuid.UUID] = []
        self.commits_at_queue: list[int] = []
        self.db: MemoryDB | None = None

    async def paid_to_date(self, _db, schedule_id: uuid.UUID) -> Decimal:
        return self.paid.get(schedule_id, Decimal("0"))

    def queue(self, nid: uuid.UUID) -> None:
        self.queued.append(nid)
        self.commits_at_queue.append(self.db.commits if self.db else -1)


@pytest.fixture(autouse=True)
def ledger(monkeypatch: pytest.MonkeyPatch) -> Ledger:
    async def totals(db, ids):
        return {sid: await billing.paid_to_date(db, sid) for sid in ids}

    monkeypatch.setattr(scheduler_service, "_paid_totals", totals)
    box = Ledger()
    monkeypatch.setattr(billing, "paid_to_date", box.paid_to_date)
    monkeypatch.setattr(notification_service, "queue_email", box.queue)
    return box


def make_customer() -> Customer:
    return Customer(id=uuid.uuid4(), user_id=uuid.uuid4(), date_of_birth=date(1980, 1, 1))


def make_policy(
    customer: Customer, status: PolicyStatus = PolicyStatus.active, number: str = "000001"
) -> Policy:
    return Policy(
        id=uuid.uuid4(),
        policy_number=f"AUTO-2026-{number}",
        customer_id=customer.id,
        policy_type=PolicyType.auto,
        status=status,
        effective_date=TODAY - timedelta(days=200),
        expiration_date=TODAY + timedelta(days=165),
        annual_premium=Decimal("1200.00"),
        payment_frequency=PaymentFrequency.monthly,
    )


def make_installment(
    policy: Policy,
    due: date,
    status: PremiumScheduleStatus = PremiumScheduleStatus.due,
    amount: str = "100.00",
) -> PremiumSchedule:
    return PremiumSchedule(
        id=uuid.uuid4(),
        policy_id=policy.id,
        due_date=due,
        amount_due=Decimal(amount),
        status=status,
    )


def notes(db: MemoryDB, kind: NotificationType) -> list[Notification]:
    return [n for n in db.added_of(Notification) if n.type == kind]


# --------------------------------------------------------------------------- #
# overdue marking                                                              #
# --------------------------------------------------------------------------- #
async def test_past_due_unpaid_installment_is_marked_and_notified_once(ledger: Ledger) -> None:
    cust = make_customer()
    pol = make_policy(cust)
    inst = make_installment(pol, TODAY - timedelta(days=3))
    db = MemoryDB(cust, pol, inst)
    ledger.db = db

    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)

    assert inst.status == PremiumScheduleStatus.overdue
    assert result == scheduler_service.OverdueSweepResult(1, 1, 0)
    [note] = notes(db, NotificationType.payment_overdue)
    assert note.user_id == cust.user_id and note.related_entity_id == inst.id
    assert "$100.00" in note.body and pol.policy_number in note.body
    assert ledger.queued == [note.id] and ledger.commits_at_queue == [1]

    # Re-running the sweep does not notify again.
    again = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert again.marked_overdue == 0 and again.notifications == 0
    assert len(notes(db, NotificationType.payment_overdue)) == 1


async def test_rerun_after_partial_failure_does_not_duplicate_notice(ledger: Ledger) -> None:
    cust = make_customer()
    pol = make_policy(cust)
    inst = make_installment(pol, TODAY - timedelta(days=2), PremiumScheduleStatus.upcoming)
    earlier = Notification(
        id=uuid.uuid4(),
        user_id=cust.user_id,
        type=NotificationType.payment_overdue,
        related_entity_id=inst.id,
        is_read=False,
    )
    db = MemoryDB(cust, pol, inst, earlier)
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert inst.status == PremiumScheduleStatus.overdue
    assert result.marked_overdue == 1 and result.notifications == 0
    assert ledger.queued == []


async def test_overdue_notice_quotes_only_the_remaining_balance(ledger: Ledger) -> None:
    customer = make_customer()
    policy = make_policy(customer)
    installment = make_installment(policy, TODAY - timedelta(days=3))
    ledger.paid[installment.id] = Decimal("80.00")
    db = MemoryDB(customer, policy, installment)

    await scheduler_service.check_overdue_premiums(db, today=TODAY)

    [notice] = notes(db, NotificationType.payment_overdue)
    assert "$20.00" in notice.body and "$100.00" not in notice.body
    assert installment.amount_due == Decimal("100.00")


async def test_installment_paid_in_full_is_settled_not_overdue(ledger: Ledger) -> None:
    cust = make_customer()
    pol = make_policy(cust)
    inst = make_installment(pol, TODAY - timedelta(days=5), PremiumScheduleStatus.overdue)
    ledger.paid[inst.id] = Decimal("100.00")
    db = MemoryDB(cust, pol, inst)
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert inst.status == PremiumScheduleStatus.paid
    assert result.marked_overdue == 0 and db.added_of(Notification) == []


async def test_due_today_and_future_installments_are_not_touched() -> None:
    cust = make_customer()
    pol = make_policy(cust)
    today_inst = make_installment(pol, TODAY, PremiumScheduleStatus.due)
    future = make_installment(pol, TODAY + timedelta(days=10), PremiumScheduleStatus.upcoming)
    db = MemoryDB(cust, pol, today_inst, future)
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert today_inst.status == PremiumScheduleStatus.due
    assert future.status == PremiumScheduleStatus.upcoming
    assert result == scheduler_service.OverdueSweepResult(0, 0, 0)
    assert db.commits == 1


@pytest.mark.parametrize("status", [PremiumScheduleStatus.paid, PremiumScheduleStatus.waived])
async def test_closed_installments_are_ignored(status: PremiumScheduleStatus) -> None:
    cust = make_customer()
    pol = make_policy(cust)
    inst = make_installment(pol, TODAY - timedelta(days=60), status)
    db = MemoryDB(cust, pol, inst)
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert inst.status == status and pol.status == PolicyStatus.active
    assert result == scheduler_service.OverdueSweepResult(0, 0, 0)


async def test_orphan_installment_is_marked_without_notice() -> None:
    inst = PremiumSchedule(
        id=uuid.uuid4(),
        policy_id=uuid.uuid4(),
        due_date=TODAY - timedelta(days=1),
        amount_due=Decimal("50"),
        status=PremiumScheduleStatus.due,
    )
    db = MemoryDB(inst)
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert inst.status == PremiumScheduleStatus.overdue
    assert result.marked_overdue == 1 and result.notifications == 0


async def test_customer_without_login_gets_no_notice() -> None:
    cust = make_customer()
    pol = make_policy(cust)
    inst = make_installment(pol, TODAY - timedelta(days=1))
    db = MemoryDB(pol, inst)  # no customer row -> no user id
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert result.marked_overdue == 1 and result.notifications == 0
    assert db.added_of(Notification) == []


async def test_default_today_is_used_when_not_given() -> None:
    result = await scheduler_service.check_overdue_premiums(MemoryDB())
    assert result == scheduler_service.OverdueSweepResult(0, 0, 0)


# --------------------------------------------------------------------------- #
# lapse                                                                        #
# --------------------------------------------------------------------------- #
async def test_policy_lapses_once_the_grace_window_has_passed(ledger: Ledger) -> None:
    cust = make_customer()
    pol = make_policy(cust)
    due = TODAY - timedelta(days=GRACE)
    inst = make_installment(pol, due, PremiumScheduleStatus.overdue)
    db = MemoryDB(cust, pol, inst)
    ledger.db = db
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)

    assert pol.status == PolicyStatus.lapsed and result.lapsed_policies == 1
    assert pol.cancellation_reason == (
        f"Non-payment: installment due {due.isoformat()} unpaid for {GRACE}+ days."
    )
    assert pol.cancelled_at is not None and pol.cancelled_at.tzinfo is not None
    [lapse] = notes(db, NotificationType.policy_lapsed)
    assert lapse.user_id == cust.user_id and lapse.related_entity_id == pol.id
    assert "30 days" in lapse.body
    assert lapse.id in ledger.queued and ledger.commits_at_queue == [1]

    await scheduler_service.check_overdue_premiums(db, today=TODAY)
    [entry] = db.added_of(AuditLog)
    assert entry.action == "policy.status_changed"
    assert entry.entity_type == "policy" and entry.entity_id == pol.id
    assert entry.old_value == {"status": "active"}
    assert entry.new_value == {"status": "lapsed", "reason": pol.cancellation_reason}


async def test_one_day_inside_the_grace_window_does_not_lapse() -> None:
    cust = make_customer()
    pol = make_policy(cust)
    inst = make_installment(
        pol, TODAY - timedelta(days=GRACE - 1), PremiumScheduleStatus.overdue
    )
    db = MemoryDB(cust, pol, inst)
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert pol.status == PolicyStatus.active and result.lapsed_policies == 0


async def test_partially_paid_installment_still_lapses(ledger: Ledger) -> None:
    cust = make_customer()
    pol = make_policy(cust)
    inst = make_installment(
        pol, TODAY - timedelta(days=GRACE + 5), PremiumScheduleStatus.overdue
    )
    ledger.paid[inst.id] = Decimal("99.99")
    db = MemoryDB(cust, pol, inst)
    await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert pol.status == PolicyStatus.lapsed


async def test_status_drift_with_no_real_balance_does_not_lapse(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lapse step re-checks the ledger even if the status says overdue."""
    cust = make_customer()
    pol = make_policy(cust)
    inst = make_installment(
        pol, TODAY - timedelta(days=GRACE + 5), PremiumScheduleStatus.overdue
    )
    db = MemoryDB(cust, pol, inst)
    calls = {"n": 0}

    async def paid(_db, _sid):
        # First call (overdue sweep) sees nothing; the lapse re-check sees it paid.
        calls["n"] += 1
        return Decimal("0") if calls["n"] == 1 else Decimal("100")

    monkeypatch.setattr(billing, "paid_to_date", paid)
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert pol.status == PolicyStatus.active and result.lapsed_policies == 0


@pytest.mark.parametrize(
    "status", [PolicyStatus.lapsed, PolicyStatus.cancelled, PolicyStatus.expired]
)
async def test_only_active_policies_are_lapsed(status: PolicyStatus) -> None:
    cust = make_customer()
    pol = make_policy(cust, status)
    inst = make_installment(
        pol, TODAY - timedelta(days=GRACE + 10), PremiumScheduleStatus.overdue
    )
    db = MemoryDB(cust, pol, inst)
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert pol.status == status and result.lapsed_policies == 0
    assert notes(db, NotificationType.policy_lapsed) == []


async def test_lapse_uses_the_oldest_unpaid_installment() -> None:
    cust = make_customer()
    pol = make_policy(cust)
    newer = make_installment(
        pol, TODAY - timedelta(days=GRACE + 1), PremiumScheduleStatus.overdue
    )
    older = make_installment(
        pol, TODAY - timedelta(days=GRACE + 31), PremiumScheduleStatus.overdue
    )
    db = MemoryDB(cust, pol, newer, older)
    await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert pol.cancellation_reason and older.due_date.isoformat() in pol.cancellation_reason


async def test_lapse_without_customer_login_still_lapses() -> None:
    cust = make_customer()
    pol = make_policy(cust)
    inst = make_installment(
        pol, TODAY - timedelta(days=GRACE + 2), PremiumScheduleStatus.overdue
    )
    db = MemoryDB(pol, inst)
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert pol.status == PolicyStatus.lapsed and result.lapsed_policies == 1


async def test_sweep_lapses_each_delinquent_policy_independently() -> None:
    cust = make_customer()
    bad = make_policy(cust, number="000001")
    good = make_policy(cust, number="000002")
    db = MemoryDB(
        cust,
        bad,
        good,
        make_installment(
            bad, TODAY - timedelta(days=GRACE + 3), PremiumScheduleStatus.overdue
        ),
        make_installment(good, TODAY - timedelta(days=3)),
    )
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert bad.status == PolicyStatus.lapsed and good.status == PolicyStatus.active
    assert result.lapsed_policies == 1 and result.marked_overdue == 1


# --------------------------------------------------------------------------- #
# storage cleanup                                                              #
# --------------------------------------------------------------------------- #
class _Rows:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, str]]:
        return self._rows


class _DocDB:
    def __init__(self, known: list[tuple[str, str]]) -> None:
        self.known = known

    async def execute(self, _stmt):
        return _Rows(self.known)

    async def stream_scalars(self, stmt):
        async def keys():
            for key in await self.scalars(stmt):
                yield key
        return keys()

    async def scalars(self, stmt):
        bucket = stmt.compile().params["storage_bucket_1"]
        return [key for name, key in self.known if name == bucket]

    async def commit(self) -> None:
        pass


class FakeStore:
    def __init__(self, objects: dict[str, list[StoredObject]]) -> None:
        self.objects = objects
        self.removed: dict[str, list[str]] = {}
        self.fail: set[str] = set()

    async def list_objects(self, bucket: str, *, prefix: str = "") -> list[StoredObject]:
        return list(self.objects.get(bucket, []))

    async def remove_objects(self, bucket: str, keys: list[str]) -> list[str]:
        failed = [k for k in keys if k in self.fail]
        self.removed.setdefault(bucket, []).extend(k for k in keys if k not in failed)
        return failed


def obj(key: str, age: timedelta | None) -> StoredObject:
    modified = None if age is None else datetime.now(UTC) - age
    return StoredObject(key=key, last_modified=modified, size=10)


async def test_cleanup_purges_old_temp_uploads_and_aged_orphans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grace = timedelta(minutes=settings.ORPHAN_OBJECT_GRACE_MINUTES)
    store = FakeStore(
        {
            Bucket.temp_uploads.value: [
                obj("t/old", timedelta(hours=25)),
                obj("t/new", timedelta(hours=1)),
                obj("t/unknown", None),
            ],
            Bucket.policy_documents.value: [
                obj("p/known", timedelta(days=30)),
                obj("p/orphan-old", grace + timedelta(minutes=5)),
                obj("p/orphan-fresh", grace - timedelta(minutes=5)),
            ],
            Bucket.claim_documents.value: [obj("c/known", timedelta(days=3))],
            Bucket.customer_documents.value: [
                # A key known in another bucket is still an orphan here.
                obj("p/known", timedelta(days=2)),
            ],
        }
    )
    monkeypatch.setattr(storage, "list_objects", store.list_objects)
    monkeypatch.setattr(storage, "remove_objects", store.remove_objects)
    db = _DocDB(
        [
            (Bucket.policy_documents.value, "p/known"),
            (Bucket.claim_documents.value, "c/known"),
        ]
    )
    result = await scheduler_service.cleanup_storage(db)  # type: ignore[arg-type]
    assert result == scheduler_service.CleanupResult(temp_deleted=1, orphan_deleted=2)
    assert store.removed == {
        Bucket.temp_uploads.value: ["t/old"],
        Bucket.policy_documents.value: ["p/orphan-old"],
        Bucket.customer_documents.value: ["p/known"],
    }


async def test_cleanup_does_not_count_objects_that_failed_to_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grace = timedelta(minutes=settings.ORPHAN_OBJECT_GRACE_MINUTES)
    store = FakeStore(
        {
            Bucket.temp_uploads.value: [
                obj("t/old-1", timedelta(hours=25)),
                obj("t/old-2", timedelta(hours=26)),
            ],
            Bucket.policy_documents.value: [
                obj("p/orphan-1", grace + timedelta(minutes=5)),
                obj("p/orphan-2", grace + timedelta(minutes=6)),
            ],
        }
    )
    store.fail = {"t/old-2", "p/orphan-1"}
    monkeypatch.setattr(storage, "list_objects", store.list_objects)
    monkeypatch.setattr(storage, "remove_objects", store.remove_objects)
    result = await scheduler_service.cleanup_storage(_DocDB([]))  # type: ignore[arg-type]
    assert result == scheduler_service.CleanupResult(temp_deleted=1, orphan_deleted=1)


async def test_cleanup_with_nothing_stale_removes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore({Bucket.temp_uploads.value: [obj("t/new", timedelta(minutes=1))]})
    monkeypatch.setattr(storage, "list_objects", store.list_objects)
    monkeypatch.setattr(storage, "remove_objects", store.remove_objects)
    result = await scheduler_service.cleanup_storage(_DocDB([]))  # type: ignore[arg-type]
    assert result == scheduler_service.CleanupResult(0, 0) and store.removed == {}


# --------------------------------------------------------------------------- #
# Bugs (strict xfail)                                                          #
# --------------------------------------------------------------------------- #
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "BUG: the overdue sweep does not look at the policy's status. cancel_policy "
        "leaves future installments open, so after a cancellation every later "
        "installment is marked overdue and the customer is told to pay 'to avoid a "
        "lapse' on a policy that no longer exists."
    ),
)
async def test_cancelled_policy_installments_are_not_chased() -> None:
    cust = make_customer()
    pol = make_policy(cust, PolicyStatus.cancelled)
    inst = make_installment(pol, TODAY - timedelta(days=2), PremiumScheduleStatus.upcoming)
    db = MemoryDB(cust, pol, inst)
    await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert notes(db, NotificationType.payment_overdue) == []


@pytest.mark.parametrize("same_manager", [False, True])
async def test_lapse_notifies_the_policys_agent(ledger: Ledger, same_manager: bool) -> None:
    cust = make_customer()
    pol = make_policy(cust)
    agent = make_user(UserRole.agent)
    pol.agent_id = agent.id
    inst = make_installment(
        pol, TODAY - timedelta(days=GRACE + 1), PremiumScheduleStatus.overdue
    )
    manager = make_user(UserRole.manager)
    if same_manager:
        pol.agent_id = manager.id
    db = MemoryDB(cust, pol, inst, agent, manager)
    ledger.db = db
    await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert pol.status == PolicyStatus.lapsed
    recipients = [n.user_id for n in notes(db, NotificationType.policy_lapsed)]
    expected = {cust.user_id, pol.agent_id, manager.id}
    assert len(recipients) == len(expected)
    assert set(recipients) == expected
    assert ledger.commits_at_queue == [1] * len(expected)
    assert set(ledger.queued) == {n.id for n in notes(db, NotificationType.policy_lapsed)}


def test_waived_installment_keeps_collections_without_collectible_balance() -> None:
    row = make_installment(make_policy(make_customer()), TODAY, PremiumScheduleStatus.waived)
    row.created_at = datetime.now(UTC)
    read = policy_service._schedule_read(row, Decimal("25.00"))
    assert read.amount_paid == 25
    assert read.balance == 0


async def test_upcoming_becomes_due_then_overdue_with_one_notice() -> None:
    customer = make_customer()
    policy = make_policy(customer)
    row = make_installment(policy, TODAY, PremiumScheduleStatus.upcoming)
    db = MemoryDB(customer, policy, row)
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert row.status == PremiumScheduleStatus.due
    assert result.notifications == 0
    tomorrow = TODAY + timedelta(days=1)
    for expected in (1, 0):
        result = await scheduler_service.check_overdue_premiums(db, today=tomorrow)
        assert row.status == PremiumScheduleStatus.overdue
        assert result.notifications == expected


async def test_backdated_schedule_preserves_first_notice_and_zero_rows_are_paid() -> None:
    customer = make_customer()
    policy = make_policy(customer)
    policy.effective_date = date.today() - timedelta(days=1)
    policy.annual_premium = Decimal("0.06")
    db = MemoryDB(customer, policy)
    await policy_service._create_premium_schedules(db, policy)
    rows = db.added_of(PremiumSchedule)
    assert rows[0].status == PremiumScheduleStatus.due
    assert rows[-1].status == PremiumScheduleStatus.paid
    result = await scheduler_service.check_overdue_premiums(db, today=date.today())
    assert result.notifications == 1


async def test_registration_during_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _DocDB([])
    bucket = Bucket.policy_documents.value
    store = FakeStore({bucket: [obj("late", timedelta(days=30))]})

    async def listing(name: str) -> list[StoredObject]:
        if name == bucket:
            db.known.append((bucket, "late"))
        return await store.list_objects(name)

    monkeypatch.setattr(storage, "list_objects", listing)
    monkeypatch.setattr(storage, "remove_objects", store.remove_objects)
    await scheduler_service.cleanup_storage(db)  # type: ignore[arg-type]
    assert not store.removed


@pytest.mark.parametrize("past_grace", [False, True])
async def test_failed_first_installment_blocks_only_its_policy(
    monkeypatch, ledger, caplog, past_grace
):
    customer = make_customer()
    first = make_policy(customer)
    second = make_policy(customer, number="000002")
    due = TODAY - timedelta(days=GRACE + 1 if past_grace else 1)
    bad = make_installment(first, due)
    good = make_installment(second, due)
    bad.id = uuid.UUID(int=1)
    db = MemoryDB(customer, first, second, bad, good)
    ledger.db = db
    notify = scheduler_service._notify_payment_overdue

    async def fail_first(db, schedule, balance, target):
        nid = await notify(db, schedule, balance, target)
        if schedule is bad:
            raise ValueError("private detail")
        return nid

    monkeypatch.setattr(scheduler_service, "_notify_payment_overdue", fail_first)
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert result == scheduler_service.OverdueSweepResult(1, 1, int(past_grace), 1)
    assert bad.status == PremiumScheduleStatus.due
    assert good.status == PremiumScheduleStatus.overdue
    assert first.status == PolicyStatus.active
    assert str(bad.id) in caplog.text and "private detail" not in caplog.text
    [note] = notes(db, NotificationType.payment_overdue)
    assert note.related_entity_id == good.id
    assert ledger.queued == [n.id for n in db.added_of(Notification)]
    assert ledger.commits_at_queue == [1] * len(ledger.queued)


async def test_failed_lapse_rolls_back_and_next_policy_lapses(monkeypatch, ledger, caplog):
    customer = make_customer()
    bad = make_policy(customer)
    bad.id = uuid.UUID(int=1)
    good = make_policy(customer, number="000002")
    due = TODAY - timedelta(days=GRACE + 1)
    db = MemoryDB(customer, bad, good, *(
        make_installment(p, due, PremiumScheduleStatus.overdue) for p in (bad, good)
    ))
    notify = scheduler_service._notify_policy_lapsed

    async def fail_first(db, policy):
        emails = await notify(db, policy)
        if policy is bad:
            raise ValueError("private detail")
        return emails

    monkeypatch.setattr(scheduler_service, "_notify_policy_lapsed", fail_first)
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert result == scheduler_service.OverdueSweepResult(0, 0, 1, 1)
    assert bad.status == PolicyStatus.active and good.status == PolicyStatus.lapsed
    assert str(bad.id) in caplog.text and "private detail" not in caplog.text
    [audit] = db.added_of(AuditLog)
    assert audit.entity_id == good.id
    [note] = notes(db, NotificationType.policy_lapsed)
    assert ledger.queued == [note.id] and db.commits == 1


@pytest.mark.parametrize("during_lapse", [False, True])
async def test_disconnect_aborts_sweep(monkeypatch, ledger, during_lapse):
    customer = make_customer()
    policy = make_policy(customer)
    row = make_installment(policy, TODAY - timedelta(days=GRACE + 1))
    db = MemoryDB(customer, policy, row)

    async def disconnect(*args):
        raise DBAPIError(None, None, ConnectionError(), connection_invalidated=True)

    target = "_notify_policy_lapsed" if during_lapse else "_notify_payment_overdue"
    monkeypatch.setattr(scheduler_service, target, disconnect)
    with pytest.raises(DBAPIError):
        await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert db.commits == 0 and not ledger.queued


@pytest.mark.parametrize("during_lapse", [False, True])
async def test_bad_aggregate_isolated_to_one_installment(monkeypatch, during_lapse):
    customer = make_customer()
    good = make_policy(customer)
    bad = make_policy(customer, number="000002")
    due = TODAY - timedelta(days=GRACE + 1)
    healthy = make_installment(good, due)
    failing = make_installment(bad, due)
    db = MemoryDB(customer, good, bad, healthy, failing)
    original = scheduler_service._paid_totals
    calls = 0

    async def aggregate(db, ids):
        nonlocal calls
        calls += 1
        if failing.id in ids and (not during_lapse or calls > 1):
            raise ValueError("invalid ledger result")
        return await original(db, ids)

    async def individual(db, sid):
        if sid == failing.id and not during_lapse:
            raise ValueError("invalid ledger result")
        return Decimal("0")

    monkeypatch.setattr(scheduler_service, "_paid_totals", aggregate)
    monkeypatch.setattr(billing, "paid_to_date", individual)
    result = await scheduler_service.check_overdue_premiums(db, today=TODAY)
    assert result.failed == result.lapsed_policies == 1
    assert good.status == PolicyStatus.lapsed
    assert bad.status == PolicyStatus.active
