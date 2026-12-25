"""Overlapping requests against a real Postgres server.

Skipped unless ``TEST_POSTGRES_URL`` is set (see ``test_migrations_postgres.py``).
The module creates one scratch database (``conctest_<random>``), migrates it with
Alembic, empties it before every test and drops it at the end.

Every request has its own session and connection, and the overlap is arranged,
not hoped for. A ``Gate`` is a third connection that holds a row lock. Requests
are started one at a time and the test waits until ``pg_stat_activity`` shows
each of them stuck on a lock before it opens the gate, so all of them have
started before any can finish. If a service stops locking its row, its plain
read passes the gate, only its write gets stuck, and it acts on what it read too
early, so the assertion on the stored rows fails.

Requests go through the real app (``ASGITransport``, real tokens, real
sessions). Sweeps, settlements and worker bodies have no endpoint and are called
directly. Faked: the email sender, the Celery publish and the Redis sign-out list.
Object storage is only reached by the decision letter tests, which fake the upload.

Lock order (row locks taken explicitly, then what the writes lock through
foreign keys). Two paths can only deadlock if they take the same rows in
opposite order:

* collect a payment: installment, then customer + user rows (FK)
* void / settle a payment: payment, installment, then user rows (FK)
* overdue sweep: installments by id, policies by id, then user rows (FK)
* approve an endorsement: endorsement, policy, then user rows (FK)
* bind a quote: quote, then customer + user rows (FK)
* claim decisions, payout, notes: claim, then customer + user rows (FK)
* demote / deactivate staff: active Super Admin rows by id, the person's
  policies by id, their claims, then the actor's user row (FK)
* email delivery: notification only
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core import storage
from app.core.database import get_db
from app.core.exceptions import ForbiddenError
from app.core.redis_client import get_redis
from app.core.security import create_access_token, password_fingerprint
from app.main import app
from app.models.audit import AuditLog
from app.models.base import Base
from app.models.billing import Payment, PremiumSchedule
from app.models.claim import Claim, ClaimNote
from app.models.customer import Customer
from app.models.document import Document
from app.models.enums import (
    ClaimStatus,
    ClaimType,
    EndorsementStatus,
    EndorsementType,
    NotificationType,
    PaymentMethod,
    PaymentStatus,
    PaymentType,
    PolicyStatus,
    PolicyType,
    PremiumScheduleStatus,
    QuoteStatus,
    UserRole,
)
from app.models.idempotency import IdempotencyKey
from app.models.notification import Notification
from app.models.policy import Endorsement, Policy
from app.models.quote import Quote
from app.models.user import User
from app.services import (
    audit_service,
    billing,
    claim_service,
    email_service,
    notification_service,
    payment_service,
    pdf_service,
    scheduler_service,
)
from app.workers import tasks as worker_tasks

asyncpg = pytest.importorskip("asyncpg")

ADMIN_URL_ENV = "TEST_POSTGRES_URL"
BACKEND_DIR = Path(__file__).resolve().parents[1]
# Long enough for a slow machine, short enough that a hang fails the test.
WAIT_SECONDS = 15
STATEMENT_TIMEOUT_MS = "30000"

pytestmark = pytest.mark.skipif(
    not os.environ.get(ADMIN_URL_ENV),
    reason=f"{ADMIN_URL_ENV} not set (Postgres concurrency tests)",
)


# --------------------------------------------------------------------------- #
# Scratch database
# --------------------------------------------------------------------------- #
def _url(driver: str, database: str | None = None) -> str:
    url: URL = make_url(os.environ[ADMIN_URL_ENV]).set(drivername=driver)
    if database:
        url = url.set(database=database)
    return url.render_as_string(hide_password=False)


async def _admin(sql: str) -> None:
    conn = await asyncpg.connect(_url("postgresql"))
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


@pytest.fixture(scope="module")
def scratch_db() -> Iterator[str]:
    name = f"conctest_{uuid.uuid4().hex[:12]}"
    asyncio.run(_admin(f'CREATE DATABASE "{name}"'))
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", "head"],
            cwd=BACKEND_DIR,
            env={**os.environ, "DATABASE_URL": _url("postgresql+asyncpg", name)},
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert proc.returncode == 0, proc.stderr
        yield name
    finally:
        asyncio.run(_admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


# --------------------------------------------------------------------------- #
# Overlap
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Waiter:
    pid: int
    query: str
    blocked_by: tuple[int, ...]


class Gate:
    """Holds ``FOR UPDATE`` on some rows until it is opened."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self._tx: Any = None

    async def close(self, model: type[Base], *ids: uuid.UUID) -> None:
        self._tx = self._conn.transaction()
        await self._tx.start()
        rows = await self._conn.fetch(
            f"SELECT id FROM {model.__tablename__} WHERE id = ANY($1::uuid[]) "
            "ORDER BY id FOR UPDATE",
            list(ids),
        )
        assert len(rows) == len(set(ids))

    async def open(self) -> None:
        if self._tx is not None:
            tx, self._tx = self._tx, None
            await tx.rollback()


class Env:
    """One test's connections to the scratch database."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], monitor: Any, gate: Gate
    ) -> None:
        self.sessions = sessions
        self.gate = gate
        self._monitor = monitor
        self._tasks: list[asyncio.Task[Any]] = []
        self.published: list[tuple[str, tuple[Any, ...]]] = []  # task name, arguments

    # --- Requests ---------------------------------------------------------- #
    def start(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(work)
        self._tasks.append(task)
        return task

    async def call(
        self, actor: User, method: str, path: str, json: Any = None, *, key: str | None = None
    ) -> httpx.Response:
        token = create_access_token(
            str(actor.id), {"pwf": password_fingerprint(actor.hashed_password)}
        )
        headers = {"Authorization": f"Bearer {token}"}
        if key:
            headers["Idempotency-Key"] = key
        # An unhandled database error (a deadlock, say) is raised, not a bare 500.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1"
        ) as client:
            return await client.request(
                method, path, json=json, headers=headers
            )

    async def in_session(self, work: Callable[..., Awaitable[Any]], *args: Any) -> Any:
        async with self.sessions() as db:
            return await work(db, *args)

    # --- Watching ---------------------------------------------------------- #
    async def waiters(self) -> list[Waiter]:
        rows = await self._monitor.fetch(
            "SELECT pid, query, pg_blocking_pids(pid) AS blockers FROM pg_stat_activity "
            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
        )
        return [Waiter(r["pid"], r["query"], tuple(r["blockers"])) for r in rows]

    async def wait_for_waiters(self, count: int) -> None:
        """Return once exactly ``count`` sessions are stuck on a lock."""
        found: list[Waiter] = []
        for _ in range(WAIT_SECONDS * 100):
            found = await self.waiters()
            if len(found) == count:
                return
            await asyncio.sleep(0.01)
        done = [t.result() for t in self._tasks if t.done()]
        raise AssertionError(f"Expected {count} waiting sessions, got {found}; {done=}")

    async def queue_up(self, *work: Coroutine[Any, Any, Any]) -> list[Any]:
        """Start each piece of work once the previous one is stuck, then let all go.

        The caller has closed the gate on a row the first piece needs.
        """
        tasks = []
        for n, item in enumerate(work, start=1):
            tasks.append(self.start(item))
            await self.wait_for_waiters(n)
        assert not any(t.done() for t in tasks)
        await self.gate.open()
        return await self.finish(*tasks)

    async def finish(self, *tasks: asyncio.Task[Any]) -> list[Any]:
        return list(await asyncio.wait_for(asyncio.gather(*tasks), WAIT_SECONDS * 2))

    async def cancel_leftovers(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # --- Rows -------------------------------------------------------------- #
    async def add(self, row: Any) -> None:
        async with self.sessions() as db:
            db.add(row)
            await db.commit()

    async def get(self, model: type[Any], row_id: uuid.UUID) -> Any:
        async with self.sessions() as db:
            row = await db.get(model, row_id)
            assert row is not None
            return row

    async def all(self, model: type[Any], *where: Any) -> list[Any]:
        async with self.sessions() as db:
            return list((await db.scalars(select(model).where(*where))).all())

    async def collected(self, schedule_id: uuid.UUID) -> Decimal:
        async with self.sessions() as db:
            total = await db.scalar(
                select(func.sum(Payment.amount)).where(
                    Payment.schedule_id == schedule_id,
                    Payment.status == PaymentStatus.completed,
                )
            )
            return Decimal(total or 0)

    async def notified(self, kind: NotificationType) -> int:
        return len(await self.all(Notification, Notification.type == kind))

    async def user(self, role: UserRole) -> User:
        user = User(
            id=uuid.uuid4(),
            email=f"{uuid.uuid4().hex}@example.com",
            hashed_password="not-a-real-hash",
            first_name="Test",
            last_name=role.value,
            role=role,
            is_active=True,
        )
        await self.add(user)
        return user

    async def customer(self) -> Customer:
        user = await self.user(UserRole.customer)
        customer = Customer(
            id=uuid.uuid4(), user_id=user.id, date_of_birth=date(1990, 1, 1)
        )
        await self.add(customer)
        return customer

    async def policy(self, customer: Customer | None = None, **values: Any) -> Policy:
        customer = customer or await self.customer()
        today = date.today()
        defaults: dict[str, Any] = {
            "id": uuid.uuid4(),
            "policy_number": f"T-{uuid.uuid4().hex[:12]}",
            "customer_id": customer.id,
            "policy_type": PolicyType.auto,
            "status": PolicyStatus.active,
            "effective_date": today - timedelta(days=100),
            "expiration_date": today + timedelta(days=264),
            "annual_premium": Decimal("1200.00"),
        }
        policy = Policy(**{**defaults, **values})
        await self.add(policy)
        return policy

    async def installment(
        self,
        policy: Policy,
        *,
        days_late: int = 0,
        status: PremiumScheduleStatus = PremiumScheduleStatus.due,
    ) -> PremiumSchedule:
        row = PremiumSchedule(
            id=uuid.uuid4(),
            policy_id=policy.id,
            due_date=date.today() - timedelta(days=days_late),
            amount_due=Decimal("100.00"),
            status=status,
        )
        await self.add(row)
        return row

    async def payment(
        self,
        customer_id: uuid.UUID,
        amount: str,
        *,
        status: PaymentStatus = PaymentStatus.completed,
        **link: Any,
    ) -> Payment:
        payout = "claim_id" in link
        row = Payment(
            id=uuid.uuid4(),
            customer_id=customer_id,
            payment_type=PaymentType.claim_payout if payout else PaymentType.premium,
            amount=Decimal(amount),
            method=PaymentMethod.cash,
            status=status,
            **link,
        )
        await self.add(row)
        return row

    async def claim(
        self, policy: Policy, status: ClaimStatus, adjuster: User | None = None
    ) -> Claim:
        claim = Claim(
            id=uuid.uuid4(),
            claim_number=f"C-{uuid.uuid4().hex[:12]}",
            policy_id=policy.id,
            customer_id=policy.customer_id,
            claim_type=ClaimType.auto_collision,
            incident_date=date.today() - timedelta(days=2),
            reported_date=date.today(),
            description="Rear-ended at a light.",
            approved_amount=Decimal("500.00") if status == ClaimStatus.approved else None,
            status=status,
            adjuster_id=adjuster.id if adjuster else None,
        )
        await self.add(claim)
        return claim

    async def endorsement(self, policy: Policy, impact: str) -> Endorsement:
        row = Endorsement(
            id=uuid.uuid4(),
            policy_id=policy.id,
            endorsement_number=f"E-{uuid.uuid4().hex[:12]}",
            type=EndorsementType.coverage_change,
            effective_date=date.today(),
            premium_impact=Decimal(impact),
            status=EndorsementStatus.pending,
        )
        await self.add(row)
        return row


@asynccontextmanager
async def _connect(dsn: str) -> AsyncIterator[Any]:
    conn = await asyncpg.connect(dsn)
    try:
        yield conn
    finally:
        await conn.close()


@pytest.fixture
async def env(scratch_db: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Env]:
    engine = create_async_engine(
        _url("postgresql+asyncpg", scratch_db),
        poolclass=NullPool,
        connect_args={"server_settings": {"statement_timeout": STATEMENT_TIMEOUT_MS}},
    )
    # Same options as ``app.core.database.AsyncSessionLocal``.
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    async def real_session() -> AsyncIterator[AsyncSession]:
        async with sessions() as db:
            try:
                yield db
            except Exception:
                await db.rollback()
                raise

    monkeypatch.setitem(app.dependency_overrides, get_db, real_session)
    # Only asked whether a token was signed out.
    redis = AsyncMock(exists=AsyncMock(return_value=0))
    monkeypatch.setitem(app.dependency_overrides, get_redis, lambda: redis)
    monkeypatch.setattr(worker_tasks, "AsyncSessionLocal", sessions)

    dsn = _url("postgresql", scratch_db)
    async with _connect(dsn) as monitor, _connect(dsn) as gate_conn:
        tables = ", ".join(f'"{name}"' for name in Base.metadata.tables)
        await monitor.execute(f"TRUNCATE {tables} CASCADE")
        # The isolation level production runs at.
        assert await monitor.fetchval("SHOW transaction_isolation") == "read committed"
        environment = Env(sessions, monitor, Gate(gate_conn))
        monkeypatch.setattr(
            worker_tasks,
            "enqueue",
            lambda task, *args, **_: environment.published.append((task.name, args)),
        )
        try:
            yield environment
        finally:
            await environment.gate.open()
            await environment.cancel_leftovers()
            await engine.dispose()


def codes(responses: list[httpx.Response]) -> list[tuple[int, str | None]]:
    """``(status, error code)`` per response, in the order the requests started."""
    return [(r.status_code, (r.json()["error"] or {}).get("code")) for r in responses]


# --------------------------------------------------------------------------- #
# Claims
# --------------------------------------------------------------------------- #
async def test_claim_is_paid_once(env: Env) -> None:
    manager, other = await env.user(UserRole.manager), await env.user(UserRole.manager)
    claim = await env.claim(await env.policy(), ClaimStatus.approved)

    await env.gate.close(Claim, claim.id)
    responses = await env.queue_up(
        env.call(manager, "POST", f"/claims/{claim.id}/pay"),
        env.call(other, "POST", f"/claims/{claim.id}/pay"),
    )

    assert codes(responses) == [(200, None), (409, "INVALID_CLAIM_STATUS")]
    [payout] = await env.all(Payment, Payment.claim_id == claim.id)
    assert payout.amount == Decimal("500.00")
    assert len(await env.all(AuditLog, AuditLog.action == "claim.paid")) == 1


async def test_claim_gets_one_decision(env: Env) -> None:
    manager, other = await env.user(UserRole.manager), await env.user(UserRole.manager)
    claim = await env.claim(await env.policy(), ClaimStatus.investigating)

    await env.gate.close(Claim, claim.id)
    responses = await env.queue_up(
        env.call(manager, "POST", f"/claims/{claim.id}/reject", {"reason": "Not covered"}),
        env.call(other, "POST", f"/claims/{claim.id}/approve", {"approved_amount": "500"}),
    )

    assert codes(responses) == [(200, None), (409, "INVALID_CLAIM_STATUS")]
    stored = await env.get(Claim, claim.id)
    assert (stored.status, stored.approved_amount) == (ClaimStatus.rejected, None)
    assert await env.notified(NotificationType.claim_approved) == 0


async def test_rejected_claim_is_disputed_or_closed_not_both(env: Env) -> None:
    admin, manager = await env.user(UserRole.super_admin), await env.user(UserRole.manager)
    claim = await env.claim(await env.policy(), ClaimStatus.rejected)

    await env.gate.close(Claim, claim.id)
    responses = await env.queue_up(
        env.call(admin, "POST", f"/claims/{claim.id}/dispute", {"reason": "Wrong"}),
        env.call(manager, "POST", f"/claims/{claim.id}/close"),
    )

    assert codes(responses) == [(200, None), (409, "INVALID_CLAIM_STATUS")]
    assert (await env.get(Claim, claim.id)).status == ClaimStatus.disputed


async def test_investigation_note_does_not_reopen_an_approved_claim(env: Env) -> None:
    """The note moves an assigned claim to investigating, so it must not act on a
    status read before the approval committed."""
    manager, adjuster = await env.user(UserRole.manager), await env.user(UserRole.adjuster)
    customer = await env.customer()
    claim = await env.claim(await env.policy(customer), ClaimStatus.assigned, adjuster)

    # The approval has the claim and is stuck writing the customer's notification.
    await env.gate.close(User, customer.user_id)
    approved, noted = await env.queue_up(
        env.call(manager, "POST", f"/claims/{claim.id}/approve", {"approved_amount": "500"}),
        env.call(
            adjuster,
            "POST",
            f"/claims/{claim.id}/notes",
            {"body": "Looked at photos", "note_type": "investigation"},
        ),
    )

    assert (approved.status_code, noted.status_code) == (200, 201)
    assert (await env.get(Claim, claim.id)).status == ClaimStatus.approved
    assert len(await env.all(ClaimNote, ClaimNote.author_id == adjuster.id)) == 1


async def test_fraud_rescore_leaves_a_claim_decided_meanwhile_alone(env: Env) -> None:
    manager, customer = await env.user(UserRole.manager), await env.customer()
    claim = await env.claim(await env.policy(customer), ClaimStatus.investigating)

    await env.gate.close(User, customer.user_id)
    approved, rescore = await env.queue_up(
        env.call(manager, "POST", f"/claims/{claim.id}/approve", {"approved_amount": "500"}),
        env.in_session(claim_service.rescore_claim_fraud, claim.id),
    )

    assert approved.status_code == 200
    assert rescore.skipped
    stored = await env.get(Claim, claim.id)
    assert (stored.status, stored.fraud_score) == (ClaimStatus.approved, None)


# --------------------------------------------------------------------------- #
# Installments
# --------------------------------------------------------------------------- #
def cash(schedule: PremiumSchedule, amount: str) -> dict[str, str]:
    return {"schedule_id": str(schedule.id), "amount": amount, "method": "cash"}


async def test_payment_retry_waits_then_replays(env: Env) -> None:
    agent = await env.user(UserRole.agent)
    schedule = await env.installment(await env.policy())
    body = cash(schedule, "20")
    await env.gate.close(PremiumSchedule, schedule.id)
    first, retry = await env.queue_up(
        env.call(agent, "POST", "/payments", body, key="payment1"),
        env.call(agent, "POST", "/payments", body, key="payment1"),
    )
    assert codes([first, retry]) == [(201, None), (201, None)]
    assert "Idempotency-Replayed" not in first.headers
    assert retry.headers["Idempotency-Replayed"] == "true"
    [payment] = await env.all(Payment)
    assert first.json()["data"]["id"] == retry.json()["data"]["id"] == str(payment.id)
    [saved] = await env.all(IdempotencyKey)
    assert saved.created_id == payment.id

    changed = await env.call(agent, "POST", "/payments", cash(schedule, "21"), key="payment1")
    assert codes([changed]) == [(422, "IDEMPOTENCY_KEY_REUSED")]
    assert await env.collected(schedule.id) == Decimal("20")


async def test_retry_takes_over_after_rollback(env: Env) -> None:
    agent = await env.user(UserRole.agent)
    schedule = await env.installment(await env.policy())
    await env.gate.close(PremiumSchedule, schedule.id)
    failed, corrected = await env.queue_up(
        env.call(agent, "POST", "/payments", cash(schedule, "101"), key="payment1"),
        env.call(agent, "POST", "/payments", cash(schedule, "20"), key="payment1"),
    )
    assert codes([failed, corrected]) == [(422, "PAYMENT_EXCEEDS_BALANCE"), (201, None)]
    assert "Idempotency-Replayed" not in corrected.headers
    [payment] = await env.all(Payment)
    [saved] = await env.all(IdempotencyKey)
    assert saved.created_id == payment.id


async def test_only_key_insert_times_out(env: Env) -> None:
    agent = await env.user(UserRole.agent)
    schedule = await env.installment(await env.policy())
    body = cash(schedule, "20")
    await env.gate.close(PremiumSchedule, schedule.id)
    first = env.start(env.call(agent, "POST", "/payments", body, key="payment1"))
    await env.wait_for_waiters(1)
    retry = env.start(env.call(agent, "POST", "/payments", body, key="payment1"))
    await env.wait_for_waiters(2)
    [busy] = await env.finish(retry)
    assert codes([busy]) == [(409, "IDEMPOTENCY_IN_PROGRESS")]
    assert not first.done()
    await env.gate.open()
    [created] = await env.finish(first)
    assert created.status_code == 201


async def test_payment_replay_after_response_failure(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await env.user(UserRole.agent)
    schedule = await env.installment(await env.policy())
    body = cash(schedule, "20")
    with monkeypatch.context() as patch:
        patch.setattr(
            payment_service, "get_payment_read", AsyncMock(side_effect=ForbiddenError("Lost"))
        )
        failed = await env.call(agent, "POST", "/payments", body, key="payment1")
        assert failed.status_code == 403
    [payment] = await env.all(Payment)
    retry = await env.call(agent, "POST", "/payments", body, key="payment1")
    assert retry.headers["Idempotency-Replayed"] == "true"
    assert retry.json()["data"]["id"] == str(payment.id)
    assert await env.collected(schedule.id) == Decimal("20")


async def test_expired_keys_are_purged(env: Env) -> None:
    agent = await env.user(UserRole.agent)
    schedule = await env.installment(await env.policy())
    for key in ("payment1", "payment2"):
        response = await env.call(agent, "POST", "/payments", cash(schedule, "20"), key=key)
        assert response.status_code == 201
    async with env.sessions() as db:
        old = await db.scalar(select(IdempotencyKey).filter_by(key="payment1"))
        assert old is not None
        old.created_at -= timedelta(days=8)
        await db.commit()
        await scheduler_service.cleanup_idempotency_keys(db)
    [recent] = await env.all(IdempotencyKey)
    assert recent.key == "payment2"
    assert len(await env.all(Payment)) == 2


@pytest.mark.parametrize(
    ("amount", "second", "total", "status"),
    [
        pytest.param(
            "100",
            (409, "INSTALLMENT_ALREADY_PAID"),
            "100",
            PremiumScheduleStatus.paid,
            id="full-twice",
        ),
        pytest.param(
            "60",
            (422, "PAYMENT_EXCEEDS_BALANCE"),
            "60",
            PremiumScheduleStatus.due,
            id="more-than-due",
        ),
        # Each alone leaves a balance; together they must mark the row paid.
        pytest.param("50", (201, None), "100", PremiumScheduleStatus.paid, id="halves"),
    ],
)
async def test_installment_is_not_over_collected(
    env: Env,
    amount: str,
    second: tuple[int, str | None],
    total: str,
    status: PremiumScheduleStatus,
) -> None:
    agent, other = await env.user(UserRole.agent), await env.user(UserRole.agent)
    schedule = await env.installment(await env.policy())

    await env.gate.close(PremiumSchedule, schedule.id)
    responses = await env.queue_up(
        env.call(agent, "POST", "/payments", cash(schedule, amount)),
        env.call(other, "POST", "/payments", cash(schedule, amount)),
    )

    assert codes(responses) == [(201, None), second]
    assert await env.collected(schedule.id) == Decimal(total)
    assert (await env.get(PremiumSchedule, schedule.id)).status == status


async def test_void_then_collection_on_one_installment(env: Env) -> None:
    """Collecting against a balance that is being voided back waits for the void."""
    manager, agent = await env.user(UserRole.manager), await env.user(UserRole.agent)
    policy = await env.policy()
    schedule = await env.installment(policy, status=PremiumScheduleStatus.paid)
    old = await env.payment(policy.customer_id, "100", schedule_id=schedule.id)

    await env.gate.close(PremiumSchedule, schedule.id)
    responses = await env.queue_up(
        env.call(manager, "POST", f"/payments/{old.id}/void", {"reason": "Bounced"}),
        env.call(agent, "POST", "/payments", cash(schedule, "100")),
    )

    assert codes(responses) == [(200, None), (201, None)]
    assert await env.collected(schedule.id) == Decimal("100")
    stored = await env.get(PremiumSchedule, schedule.id)
    assert stored.status == PremiumScheduleStatus.paid


async def test_two_voids_on_one_installment_reopen_it(env: Env) -> None:
    manager, other = await env.user(UserRole.manager), await env.user(UserRole.manager)
    policy = await env.policy()
    schedule = await env.installment(policy, status=PremiumScheduleStatus.paid)
    halves = [
        await env.payment(policy.customer_id, "50", schedule_id=schedule.id) for _ in range(2)
    ]

    await env.gate.close(PremiumSchedule, schedule.id)
    responses = await env.queue_up(
        env.call(manager, "POST", f"/payments/{halves[0].id}/void", {"reason": "Bounced"}),
        env.call(other, "POST", f"/payments/{halves[1].id}/void", {"reason": "Bounced"}),
    )

    assert codes(responses) == [(200, None), (200, None)]
    assert await env.collected(schedule.id) == 0
    stored = await env.get(PremiumSchedule, schedule.id)
    assert stored.status == PremiumScheduleStatus.due


async def test_settlement_runs_once(env: Env) -> None:
    policy = await env.policy()
    schedule = await env.installment(policy)
    pending = await env.payment(
        policy.customer_id, "100", status=PaymentStatus.pending, schedule_id=schedule.id
    )

    await env.gate.close(Payment, pending.id)
    results = await env.queue_up(
        env.in_session(payment_service.settle_payment, pending.id),
        env.in_session(payment_service.settle_payment, pending.id),
    )

    assert [r.outcome for r in results] == ["completed", "skipped"]
    assert await env.notified(NotificationType.payment_received) == 1
    assert await env.collected(schedule.id) == Decimal("100")


# --------------------------------------------------------------------------- #
# Void against payout
# --------------------------------------------------------------------------- #
async def test_payout_is_voided_once(env: Env) -> None:
    manager, other = await env.user(UserRole.manager), await env.user(UserRole.manager)
    policy = await env.policy()
    claim = await env.claim(policy, ClaimStatus.paid)
    payout = await env.payment(policy.customer_id, "500", claim_id=claim.id)

    await env.gate.close(Payment, payout.id)
    responses = await env.queue_up(
        env.call(manager, "POST", f"/payments/{payout.id}/void", {"reason": "Wrong one"}),
        env.call(other, "POST", f"/payments/{payout.id}/void", {"reason": "Wrong one"}),
    )

    assert codes(responses) == [(200, None), (409, "PAYMENT_ALREADY_VOIDED")]
    stored = await env.get(Payment, payout.id)
    assert stored.notes.count("Voided") == 1
    assert len(await env.all(AuditLog, AuditLog.action == "payment.voided")) == 1


async def test_void_and_payout_for_one_customer_do_not_block_each_other(env: Env) -> None:
    """They share only the customer and user rows, through foreign keys."""
    manager = await env.user(UserRole.manager)
    policy = await env.policy()
    schedule = await env.installment(policy, status=PremiumScheduleStatus.paid)
    premium = await env.payment(policy.customer_id, "100", schedule_id=schedule.id)
    claim = await env.claim(policy, ClaimStatus.approved)

    await env.gate.close(PremiumSchedule, schedule.id)
    void = env.start(
        env.call(manager, "POST", f"/payments/{premium.id}/void", {"reason": "Bounced"})
    )
    await env.wait_for_waiters(1)
    # The void is half done and holds its payment; the payout still goes through.
    paid = await env.finish(env.start(env.call(manager, "POST", f"/claims/{claim.id}/pay")))
    assert codes(paid) == [(200, None)]
    assert not void.done()
    await env.gate.open()
    assert codes(await env.finish(void)) == [(200, None)]


async def test_payout_void_does_not_wait_for_the_claim(env: Env) -> None:
    """A claim transition and the void of its payout never hold each other's row."""
    manager = await env.user(UserRole.manager)
    policy = await env.policy()
    claim = await env.claim(policy, ClaimStatus.paid)
    payout = await env.payment(policy.customer_id, "500", claim_id=claim.id)

    await env.gate.close(Claim, claim.id)
    closing = env.start(env.call(manager, "POST", f"/claims/{claim.id}/close"))
    await env.wait_for_waiters(1)
    voided = await env.finish(
        env.start(
            env.call(manager, "POST", f"/payments/{payout.id}/void", {"reason": "Wrong"})
        )
    )
    assert codes(voided) == [(200, None)]
    assert not closing.done()
    await env.gate.open()
    assert codes(await env.finish(closing)) == [(200, None)]


# --------------------------------------------------------------------------- #
# Quotes
# --------------------------------------------------------------------------- #
async def test_quote_is_bound_once(env: Env) -> None:
    agent, other = await env.user(UserRole.agent), await env.user(UserRole.agent)
    quote = Quote(
        id=uuid.uuid4(),
        customer_id=(await env.customer()).id,
        policy_type=PolicyType.auto,
        status=QuoteStatus.approved,
        quoted_premium=Decimal("1200.00"),
        policy_details={"vin": "1HGCM82633A004352"},
        effective_date=date.today(),
        expiry_date=date.today() + timedelta(days=30),
    )
    await env.add(quote)

    await env.gate.close(Quote, quote.id)
    responses = await env.queue_up(
        env.call(agent, "POST", f"/quotes/{quote.id}/bind"),
        env.call(other, "POST", f"/quotes/{quote.id}/bind"),
    )

    assert codes(responses) == [(200, None), (409, "QUOTE_NOT_APPROVED")]
    [policy] = await env.all(Policy, Policy.quote_id == quote.id)
    assert policy.agent_id == agent.id
    assert len(await env.all(PremiumSchedule)) == 12


# --------------------------------------------------------------------------- #
# Endorsements
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("first", "second", "premium", "status"),
    [
        ("approve", "approve", "1300", EndorsementStatus.approved),
        ("approve", "reject", "1300", EndorsementStatus.approved),
        ("reject", "approve", "1200", EndorsementStatus.rejected),
    ],
)
async def test_endorsement_gets_one_decision(
    env: Env, first: str, second: str, premium: str, status: EndorsementStatus
) -> None:
    manager, other = await env.user(UserRole.manager), await env.user(UserRole.manager)
    policy = await env.policy()
    change = await env.endorsement(policy, "100")
    path = f"/policies/{policy.id}/endorsements/{change.id}"

    await env.gate.close(Endorsement, change.id)
    responses = await env.queue_up(
        env.call(manager, "POST", f"{path}/{first}"),
        env.call(other, "POST", f"{path}/{second}"),
    )

    assert codes(responses) == [(200, None), (409, "INVALID_ENDORSEMENT_STATUS")]
    assert (await env.get(Policy, policy.id)).annual_premium == Decimal(premium)
    assert (await env.get(Endorsement, change.id)).status == status


async def test_two_endorsements_on_one_policy_add_up(env: Env) -> None:
    manager, other = await env.user(UserRole.manager), await env.user(UserRole.manager)
    policy = await env.policy()
    one, two = await env.endorsement(policy, "100"), await env.endorsement(policy, "200")

    await env.gate.close(Policy, policy.id)
    responses = await env.queue_up(
        env.call(manager, "POST", f"/policies/{policy.id}/endorsements/{one.id}/approve"),
        env.call(other, "POST", f"/policies/{policy.id}/endorsements/{two.id}/approve"),
    )

    assert codes(responses) == [(200, None), (200, None)]
    assert (await env.get(Policy, policy.id)).annual_premium == Decimal("1500")


async def test_endorsements_requested_together_get_their_own_numbers(env: Env) -> None:
    agent, other = await env.user(UserRole.agent), await env.user(UserRole.agent)
    policy = await env.policy()
    body = {"type": "other", "effective_date": date.today().isoformat()}

    await env.gate.close(Policy, policy.id)
    responses = await env.queue_up(
        env.call(agent, "POST", f"/policies/{policy.id}/endorsements", body),
        env.call(other, "POST", f"/policies/{policy.id}/endorsements", body),
    )

    numbers = [r.json()["data"]["endorsement_number"] for r in responses]
    assert numbers == [f"END-{policy.policy_number}-{n:03d}" for n in (1, 2)]


# --------------------------------------------------------------------------- #
# Overdue and lapse sweep
# --------------------------------------------------------------------------- #
async def test_sweep_waits_for_a_payment_in_progress(env: Env) -> None:
    """The payment got there first, so the policy is current and stays active."""
    agent, customer = await env.user(UserRole.agent), await env.customer()
    policy = await env.policy(customer)
    schedule = await env.installment(policy, days_late=40)

    # The payment has passed its balance check and is stuck inserting the row.
    await env.gate.close(Customer, customer.id)
    paid, sweep = await env.queue_up(
        env.call(agent, "POST", "/payments", cash(schedule, "100")),
        env.in_session(scheduler_service.check_overdue_premiums),
    )

    assert paid.status_code == 201
    assert (sweep.marked_overdue, sweep.lapsed_policies) == (0, 0)
    assert (await env.get(Policy, policy.id)).status == PolicyStatus.active
    stored = await env.get(PremiumSchedule, schedule.id)
    assert stored.status == PremiumScheduleStatus.paid
    assert await env.notified(NotificationType.policy_lapsed) == 0
    assert await env.notified(NotificationType.payment_overdue) == 0


async def test_payment_waits_for_a_sweep_in_progress(env: Env) -> None:
    """The sweep got there first: the lapse stands and the money is still counted."""
    agent = await env.user(UserRole.agent)
    policy = await env.policy()
    schedule = await env.installment(policy, days_late=40)

    # The sweep has the installment and is stuck on the policy.
    await env.gate.close(Policy, policy.id)
    sweep, paid = await env.queue_up(
        env.in_session(scheduler_service.check_overdue_premiums),
        env.call(agent, "POST", "/payments", cash(schedule, "100")),
    )

    assert (sweep.marked_overdue, sweep.lapsed_policies) == (1, 1)
    assert paid.status_code == 201
    assert (await env.get(Policy, policy.id)).status == PolicyStatus.lapsed
    stored = await env.get(PremiumSchedule, schedule.id)
    assert stored.status == PremiumScheduleStatus.paid


async def test_overlapping_sweeps_lapse_and_notify_once(env: Env) -> None:
    policies = [await env.policy() for _ in range(3)]
    schedules = [await env.installment(p, days_late=40) for p in policies]

    await env.gate.close(PremiumSchedule, *(s.id for s in schedules))
    results = await env.queue_up(
        env.in_session(scheduler_service.check_overdue_premiums),
        env.in_session(scheduler_service.check_overdue_premiums),
    )

    assert [r.lapsed_policies for r in results] == [3, 0]
    assert await env.notified(NotificationType.policy_lapsed) == 3
    assert await env.notified(NotificationType.payment_overdue) == 3


async def test_sweep_does_not_lapse_a_policy_being_cancelled(env: Env) -> None:
    agent, customer = await env.user(UserRole.agent), await env.customer()
    policy = await env.policy(customer)
    await env.installment(policy, days_late=40, status=PremiumScheduleStatus.overdue)

    # The cancellation has the policy and is stuck writing its notification.
    await env.gate.close(User, customer.user_id)
    cancelled, sweep = await env.queue_up(
        env.call(agent, "POST", f"/policies/{policy.id}/cancel", {"reason": "Sold the car"}),
        env.in_session(scheduler_service.check_overdue_premiums),
    )

    assert cancelled.status_code == 200
    assert sweep.lapsed_policies == 0
    stored = await env.get(Policy, policy.id)
    assert stored.status == PolicyStatus.cancelled
    assert stored.cancellation_reason == "Sold the car"


async def test_sweep_survives_a_database_error_on_one_installment(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Postgres refuses every statement after an error, until the savepoint is undone."""
    bad, good = await env.policy(), await env.policy()
    failing = await env.installment(bad, days_late=40)
    healthy = await env.installment(good, days_late=40)
    # Exercise both the grouped read and the per-installment recovery path.
    grouped = scheduler_service._paid_totals

    async def fail_batch(db, ids):
        if failing.id in ids:
            await db.execute(select(1 / func.length("")))
        return await grouped(db, ids)

    monkeypatch.setattr(scheduler_service, "_paid_totals", fail_batch)
    real = billing.paid_to_date

    async def paid_to_date(db: AsyncSession, schedule_id: uuid.UUID) -> Decimal:
        if schedule_id == failing.id:
            await db.execute(select(1 / func.length("")))
        return await real(db, schedule_id)

    monkeypatch.setattr(billing, "paid_to_date", paid_to_date)
    result = await env.in_session(scheduler_service.check_overdue_premiums)

    assert (result.marked_overdue, result.lapsed_policies, result.failed) == (1, 1, 1)
    assert (await env.get(Policy, good.id)).status == PolicyStatus.lapsed
    assert (await env.get(PremiumSchedule, healthy.id)).status == PremiumScheduleStatus.overdue
    assert (await env.get(Policy, bad.id)).status == PolicyStatus.active
    assert (await env.get(PremiumSchedule, failing.id)).status != PremiumScheduleStatus.overdue
    assert await env.notified(NotificationType.policy_lapsed) == 1

    monkeypatch.setattr(billing, "paid_to_date", real)
    monkeypatch.setattr(scheduler_service, "_paid_totals", grouped)
    retry = await env.in_session(scheduler_service.check_overdue_premiums)
    assert (retry.marked_overdue, retry.lapsed_policies, retry.failed) == (1, 1, 0)


# --------------------------------------------------------------------------- #
# Last Super Admin
# --------------------------------------------------------------------------- #
DEMOTE = ("PATCH", "", {"role": "manager"})
DEACTIVATE: tuple[str, str, dict[str, str]] = ("POST", "/deactivate", {})


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(DEMOTE, DEMOTE, id="demote-demote"),
        pytest.param(DEACTIVATE, DEACTIVATE, id="deactivate-deactivate"),
        pytest.param(DEMOTE, DEACTIVATE, id="demote-deactivate"),
    ],
)
async def test_two_super_admins_cannot_remove_each_other(
    env: Env,
    first: tuple[str, str, dict[str, str]],
    second: tuple[str, str, dict[str, str]],
) -> None:
    one, two = await env.user(UserRole.super_admin), await env.user(UserRole.super_admin)

    await env.gate.close(User, one.id, two.id)
    responses = await env.queue_up(
        env.call(one, first[0], f"/admin/users/{two.id}{first[1]}", first[2]),
        env.call(two, second[0], f"/admin/users/{one.id}{second[1]}", second[2]),
    )

    assert codes(responses) == [(200, None), (409, "LAST_SUPER_ADMIN")]
    [left] = await env.all(
        User, User.role == UserRole.super_admin, User.is_active.is_(True)
    )
    assert left.id == one.id


# --------------------------------------------------------------------------- #
# Notification email
# --------------------------------------------------------------------------- #
async def pending_notice(env: Env, user: User, *, rollback: bool = False) -> uuid.UUID:
    async with env.sessions() as db:
        note = await notification_service.emit(
            db, user_id=user.id, notification_type=NotificationType.general,
            title="T", body="B",
        )
        nid = note.id
        assert note.email_next_attempt_at is not None
        note.email_requested_at = datetime.now(UTC) - timedelta(minutes=10)
        note.email_next_attempt_at = datetime.now(UTC) - timedelta(minutes=7)
        await db.flush()
        if rollback:
            await db.rollback()
        else:
            await db.commit()
        return nid


@pytest.mark.parametrize("rollback", [False, True])
async def test_sweep_without_publish(
    env: Env, monkeypatch: pytest.MonkeyPatch, rollback: bool
) -> None:
    user = await env.user(UserRole.agent)
    nid = await pending_notice(env, user, rollback=rollback)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(email_service, "send_email", send)
    assert await env.in_session(notification_service.sweep_emails) == int(not rollback)
    assert await env.in_session(notification_service.sweep_emails) == 0
    assert send.await_count == int(not rollback)
    if not rollback:
        note = await env.get(Notification, nid)
        assert note.sent_via_email and note.email_attempts == 1


async def test_sweep_passes_locked_notice_and_ignores_legacy_rows(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await env.user(UserRole.agent)
    legacy = Notification(user_id=user.id, type=NotificationType.general)
    await env.add(legacy)
    locked = await pending_notice(env, user)
    ready = await pending_notice(env, user)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(email_service, "send_email", send)

    await env.gate.close(Notification, locked)
    assert await asyncio.wait_for(
        env.in_session(notification_service.sweep_emails), WAIT_SECONDS
    ) == 1
    assert (await env.get(Notification, ready)).sent_via_email
    assert (await env.get(Notification, locked)).email_attempts == 0
    await env.gate.open()
    assert await env.in_session(notification_service.sweep_emails) == 1
    assert (await env.get(Notification, legacy.id)).email_attempts == 0
    assert send.await_count == 2


@pytest.mark.parametrize("normal", [False, True])
async def test_sweep_skips_inflight_email(
    env: Env, monkeypatch: pytest.MonkeyPatch, normal: bool
) -> None:
    user = await env.user(UserRole.agent)
    nid = await pending_notice(env, user)
    sending, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def slow_send(**kwargs: Any) -> bool:
        sent.append(kwargs["to"])
        sending.set()
        await release.wait()
        return True

    monkeypatch.setattr(email_service, "send_email", slow_send)
    first = env.start(
        worker_tasks._send_notification_email(str(nid))
        if normal else env.in_session(notification_service.sweep_emails)
    )
    await asyncio.wait_for(sending.wait(), WAIT_SECONDS)
    assert (await env.get(Notification, nid)).email_attempts == 1
    assert await asyncio.wait_for(
        env.in_session(notification_service.sweep_emails), WAIT_SECONDS
    ) == 0
    release.set()
    assert await env.finish(first) == [1]
    assert sent == [user.email]
    assert (await env.get(Notification, nid)).sent_via_email


async def test_attempt_survives_failed_commit_after_smtp(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    nid = await pending_notice(env, await env.user(UserRole.agent))
    ids = []

    async with env.sessions() as db:
        async def accepted(**kwargs: Any) -> bool:
            ids.append(kwargs["message_id"])
            monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("lost")))
            return True

        monkeypatch.setattr(email_service, "send_email", accepted)
        with pytest.raises(RuntimeError, match="lost"):
            await notification_service.deliver_email(db, nid)

    # A duplicate task before the retry is due sends nothing.
    with pytest.raises(RuntimeError, match="delivery failed"):
        await worker_tasks._send_notification_email(str(nid))
    async with env.sessions() as retry:
        note = await retry.get(Notification, nid)
        assert note and note.email_attempts == 1 and not note.sent_via_email
        note.email_next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        await retry.commit()
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(email_service, "send_email", send)
    assert await env.in_session(notification_service.sweep_emails) == 1
    assert ids == [send.await_args.kwargs["message_id"]]


async def test_overlapping_email_tasks_send_one_email(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await env.user(UserRole.agent)
    notification = Notification(
        id=uuid.uuid4(), user_id=user.id, type=NotificationType.general, title="T", body="B",
        email_requested_at=datetime.now(UTC),
    )
    await env.add(notification)
    sent: list[str] = []
    sending, finish_sending = asyncio.Event(), asyncio.Event()

    async def slow_send(*, to: str, **_: Any) -> bool:
        sent.append(to)
        sending.set()
        await finish_sending.wait()
        return True

    monkeypatch.setattr(email_service, "send_email", slow_send)

    first = env.start(worker_tasks._send_notification_email(str(notification.id)))
    await asyncio.wait_for(sending.wait(), WAIT_SECONDS)
    second = env.start(worker_tasks._send_notification_email(str(notification.id)))
    await env.wait_for_waiters(1)
    finish_sending.set()

    assert await env.finish(first, second) == [True, True]
    assert sent == [user.email]
    assert (await env.get(Notification, notification.id)).sent_via_email


# --------------------------------------------------------------------------- #
# Decision letters
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("second", ["same-event", "queued-before-the-event-id"])
@pytest.mark.parametrize("decision", ["approved", "rejected"])
async def test_overlapping_letter_tasks_file_one_letter(
    env: Env, monkeypatch: pytest.MonkeyPatch, decision: str, second: str
) -> None:
    manager = await env.user(UserRole.manager)
    claim = await env.claim(await env.policy(), ClaimStatus.investigating)
    path, body = {
        "approved": ("approve", {"approved_amount": "432.10"}),
        "rejected": ("reject", {"reason": "Flood is excluded"}),
    }[decision]
    decided = await env.call(manager, "POST", f"/claims/{claim.id}/{path}", body)
    assert decided.status_code == 200

    # What the endpoint really published, so the audit row is the stored one.
    letter = worker_tasks.generate_claim_decision_letter.name
    [args] = [args for name, args in env.published if name == letter]
    event = await env.get(AuditLog, uuid.UUID(args[3]))
    assert (event.action, event.entity_id) == (f"claim.{decision}", claim.id)
    other_args = args if second == "same-event" else args[:3]

    uploads: list[str] = []
    rendered: list[Any] = []
    render = pdf_service.render_claim_decision_letter

    async def upload(_bucket: str, key: str, *_: Any) -> None:
        uploads.append(key)

    def recording_render(data: Any) -> bytes:
        rendered.append(data)
        return render(data)

    monkeypatch.setattr(storage, "put_object", upload)
    monkeypatch.setattr(pdf_service, "render_claim_decision_letter", recording_render)

    await env.gate.close(Claim, claim.id)
    filed = await env.queue_up(
        worker_tasks._generate_claim_decision_letter(*args),
        worker_tasks._generate_claim_decision_letter(*other_args),
    )

    [document] = await env.all(Document, Document.owner_id == claim.id)
    assert filed == [str(document.id)] * 2
    assert uploads == [document.storage_key]
    expected = (Decimal("432.10"), None) if decision == "approved" else (None, body["reason"])
    assert [(d.approved_amount, d.reason) for d in rendered] == [expected] * 2


# --------------------------------------------------------------------------- #
# Paths that lock the same rows in opposite order
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("kind", ["claim", "endorsement"])
async def test_demotion_does_not_deadlock_with_a_super_admins_decision(
    env: Env, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Demotion locks every Super Admin, then the person's policies and claims. A
    Super Admin's decision locks a claim or policy, then refers to their own user
    row from the audit log."""
    actor, target, decider = [await env.user(UserRole.super_admin) for _ in range(3)]
    heir = await env.user(UserRole.manager)
    policy = await env.policy(agent_id=target.id)
    if kind == "claim":
        claim = await env.claim(policy, ClaimStatus.approved, target)
        path, action = f"/claims/{claim.id}/pay", "claim.paid"
    else:
        change = await env.endorsement(policy, "100")
        path = f"/policies/{policy.id}/endorsements/{change.id}/approve"
        action = "endorsement.approved"

    has_lock, carry_on = asyncio.Event(), asyncio.Event()
    record = audit_service.record

    async def pausing_record(db: AsyncSession, **kwargs: Any) -> AuditLog:
        if kwargs["action"] == action:
            has_lock.set()
            await carry_on.wait()
        return await record(db, **kwargs)

    monkeypatch.setattr(audit_service, "record", pausing_record)

    decision = env.start(env.call(decider, "POST", path))
    await asyncio.wait_for(has_lock.wait(), WAIT_SECONDS)
    reassign = {"reassign_agent_id": str(heir.id), "reassign_adjuster_id": str(heir.id)}
    demotion = env.start(
        env.call(actor, "PATCH", f"/admin/users/{target.id}", {"role": "manager", **reassign})
    )
    await env.wait_for_waiters(1)  # on the claim or policy the decision holds
    carry_on.set()

    assert codes(await env.finish(decision, demotion)) == [(200, None), (200, None)]
    assert (await env.get(User, target.id)).role == UserRole.manager


async def test_reassigning_a_book_does_not_deadlock_with_the_sweep(env: Env) -> None:
    """Both lock several policies, so both have to go by id."""
    admin = await env.user(UserRole.super_admin)
    agent, heir = await env.user(UserRole.agent), await env.user(UserRole.agent)
    low, high = sorted([uuid.uuid4(), uuid.uuid4()])
    customers = {low: await env.customer(), high: await env.customer()}
    # Stored highest id first: an unordered UPDATE reaches them in that order.
    for policy_id in (high, low):
        policy = await env.policy(customers[policy_id], id=policy_id, agent_id=agent.id)
        await env.installment(policy, days_late=40, status=PremiumScheduleStatus.overdue)

    # The sweep has the low policy and is stuck notifying its customer.
    await env.gate.close(User, customers[low].user_id)
    sweep, deactivated = await env.queue_up(
        env.in_session(scheduler_service.check_overdue_premiums),
        env.call(
            admin,
            "POST",
            f"/admin/users/{agent.id}/deactivate",
            {"reassign_agent_id": str(heir.id)},
        ),
    )

    assert sweep.lapsed_policies == 2
    assert deactivated.status_code == 200
    stored = await env.all(Policy)
    assert {(p.status, p.agent_id) for p in stored} == {(PolicyStatus.lapsed, heir.id)}


async def test_void_settlement_collection_and_sweep_share_one_order(env: Env) -> None:
    """Payment, installment, policy: all four at once on one late installment."""
    manager, agent = await env.user(UserRole.manager), await env.user(UserRole.agent)
    policy = await env.policy()
    schedule = await env.installment(policy, days_late=40)
    settled = await env.payment(policy.customer_id, "30", schedule_id=schedule.id)
    pending = await env.payment(
        policy.customer_id, "30", status=PaymentStatus.pending, schedule_id=schedule.id
    )

    await env.gate.close(PremiumSchedule, schedule.id)
    # A deadlock would be raised here by whichever of them Postgres cancelled.
    void, settlement, paid, _ = await env.queue_up(
        env.call(manager, "POST", f"/payments/{settled.id}/void", {"reason": "Bounced"}),
        env.in_session(payment_service.settle_payment, pending.id),
        env.call(agent, "POST", "/payments", cash(schedule, "40")),
        env.in_session(scheduler_service.check_overdue_premiums),
    )

    assert (void.status_code, settlement.outcome, paid.status_code) == (200, "completed", 201)
    assert await env.collected(schedule.id) == Decimal("70")
    stored = await env.get(PremiumSchedule, schedule.id)
    assert stored.status == PremiumScheduleStatus.overdue
