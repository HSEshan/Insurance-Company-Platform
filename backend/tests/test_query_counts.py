"""Count real SQLite statements without requiring an async SQLite driver."""

import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.ext.asyncio import AsyncResult
from sqlalchemy.orm import Session

from app.models.base import Base
from app.models.enums import UserRole
from app.models.user import User
from app.services import (
    audit_service,
    claim_service,
    customer_service,
    endorsement_service,
    notification_service,
    payment_service,
    policy_service,
    quote_service,
    scheduler_service,
    staff_service,
)
from app.services import (
    report_service as reports,
)


class CountingSession:
    def __init__(self, session):
        self.session = session
        self.sql = []
        self.streams = []
        event.listen(session.get_bind(), "before_cursor_execute", self.record)

    def record(self, conn, cursor, sql, params, context, many):
        self.sql.append(sql)

    async def execute(self, stmt):
        return self.session.execute(stmt)

    async def scalar(self, stmt):
        return self.session.scalar(stmt)

    async def scalars(self, stmt):
        return self.session.scalars(stmt)

    async def stream(self, stmt):
        self.streams.append(stmt.get_execution_options().get("yield_per"))
        return AsyncResult(self.session.execute(stmt))

    async def stream_scalars(self, stmt):
        return (await self.stream(stmt)).scalars()

    @asynccontextmanager
    async def begin_nested(self):
        with self.session.begin_nested():
            yield

    async def commit(self):
        self.session.commit()


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    with Session(engine) as session:
        # Nullable fixture columns allow sparse rows and avoid PG-only DDL types.
        for table in Base.metadata.tables.values():
            columns = ", ".join(f'"{col.name}"' for col in table.columns)
            session.connection().exec_driver_sql(f'CREATE TABLE "{table.name}" ({columns})')
        yield CountingSession(session)
    engine.dispose()


def seed(db, n):
    actor = User(id=uuid.uuid4(), role=UserRole.customer)
    customer = uuid.uuid4()
    insert = db.session.connection().exec_driver_sql
    insert("INSERT INTO customers (id,user_id) VALUES (?,?)", (customer.hex, actor.id.hex))
    for i in range(n):
        pid = uuid.uuid4().hex
        insert(
            "INSERT INTO policies (id,customer_id,status,policy_type,policy_number,"
            "effective_date,expiration_date,annual_premium) VALUES (?,?,?,?,?,?,?,?)",
            (
                pid,
                customer.hex,
                "active",
                "auto",
                str(i),
                f"2025-01-{i + 1:02}",
                "2026-01-01",
                50,
            ),
        )
        if i:
            for day, status in [(3, "due"), (1, "paid"), (2, "upcoming")]:
                insert(
                    "INSERT INTO premium_schedules (id,policy_id,status,due_date,amount_due)"
                    " VALUES (?,?,?,?,?)",
                    (uuid.uuid4().hex, pid, status, f"2026-01-0{day}", day),
                )
    db.sql.clear()
    return actor, customer


async def test_dashboard_next_payment_is_remaining_balance(db):
    actor, customer = seed(db, 2)
    sql = db.session.connection().exec_driver_sql
    for day, status, amount in [
        (2, "completed", "0.50"),
        (2, "completed", "0.25"),
        (2, "voided", "0.75"),
        (2, "pending", "0.25"),
        (3, "completed", "1.00"),
    ]:
        sql(
            "INSERT INTO payments (id, customer_id, schedule_id, payment_type, status, amount)"
            "SELECT ?, ?, id, 'premium', ?, CAST(? AS NUMERIC) "
            "FROM premium_schedules WHERE due_date = ?",
            (uuid.uuid4().hex, customer.hex, status, amount, f"2026-01-0{day}"),
        )
    db.sql.clear()
    card = (await reports.customer_dashboard(db, actor)).active_policies[0]
    assert card.next_payment_amount == Decimal("1.25")
    assert len(db.sql) == 5


async def test_dashboard_includes_all_open_claims(db):
    actor, customer = seed(db, 1)
    for i in range(12):
        db.session.connection().exec_driver_sql(
            "INSERT INTO claims (id, customer_id, claim_number, status, incident_date) "
            "VALUES (?, ?, ?, ?, '2026-01-01')",
            (uuid.uuid4().hex, customer.hex, str(i), "submitted" if i < 11 else "closed"),
        )
    claims = (await reports.customer_dashboard(db, actor)).open_claims
    assert {c.claim_number for c in claims} == {str(i) for i in range(11)}


@pytest.mark.parametrize("n", [1, 12])
async def test_dashboard(db, n):
    actor, _ = seed(db, n)
    cards = (await reports.customer_dashboard(db, actor)).active_policies
    assert [c.policy_number for c in cards] == list(map(str, reversed(range(n))))
    assert cards[-1].next_payment_date is None
    for card in cards[:-1]:
        assert (card.next_payment_date, card.next_payment_amount) == (
            date(2026, 1, 2),
            Decimal("2.00"),
        )
    assert len(db.sql) == 5
    assert db.streams == [500]


async def test_queue_and_averages(db):
    actor = User(id=uuid.uuid4(), role=UserRole.adjuster)
    db.session.connection().exec_driver_sql(
        "INSERT INTO claims (id,status,created_at,updated_at,adjuster_id) VALUES (?,?,?,?,?)",
        [
            (uuid.uuid4().hex, "closed", "2025-01-01 23:59", "2025-01-03 00:00", actor.id.hex)
            for _ in range(501)
        ],
    )
    db.sql.clear()
    dash = await reports.adjuster_dashboard(db, actor)
    assert len(db.sql) == 4
    assert db.streams == [500, 500, 500]
    assert dash.avg_days_to_resolution_personal == dash.avg_days_to_resolution_team == 2


async def test_history(db):
    _, customer = seed(db, 2)
    csv = await reports.export_customer_policy_history_csv(db, customer)
    assert [row.split(",")[0] for row in csv.splitlines()] == ["policy_number", "1", "0"]
    assert len(db.sql) == 1 and db.streams == [500]


async def test_sweep(db):
    seed(db, 12)
    result = await scheduler_service.check_overdue_premiums(db, today=date(2026, 1, 2))
    assert result.failed == result.lapsed_policies == result.marked_overdue == 0
    reads = [s for s in db.sql if s.startswith("SELECT")]
    assert len(reads) == 3
    assert db.streams == [500, 500]


async def test_empty_cleanup(db, monkeypatch):
    async def empty(bucket):
        return []

    monkeypatch.setattr(scheduler_service.storage, "list_objects", empty)
    await scheduler_service.cleanup_storage(db)
    assert not db.sql


async def test_contact_scan(db):
    actor, customer = seed(db, 1)
    from app.models.customer import Customer

    assert not await claim_service._contact_changed_recently(
        db, Customer(id=customer, user_id=actor.id), until=datetime.now()
    )
    assert len(db.sql) == 1 and db.streams == [500]


async def test_read_budgets(db):
    actor = User(id=uuid.uuid4(), role=UserRole.manager)
    page = dict(actor=actor, page=1, per_page=10)
    for call, kwargs, count in [
        (customer_service.list_customers, dict(page=1, per_page=10, search=None), 2),
        (claim_service.list_claims, page, 2),
        (policy_service.list_policies, page, 2),
        (quote_service.list_quotes, page, 2),
        (payment_service.list_payments, dict(actor=actor), 2),
        (staff_service.list_staff, {}, 2),
        (notification_service.list_notifications, dict(actor=actor), 2),
        (audit_service.list_logs, {}, 2),
        (audit_service.export_csv, {}, 1),
        (endorsement_service.list_endorsements, dict(policy_id=actor.id), 1),
        (reports.agent_dashboard, dict(actor=actor), 6),
        (reports.export_claims_summary_csv, {}, 1),
        (reports.export_billing_summary_csv, {}, 1),
        (reports.export_agent_production_csv, {}, 1),
        (reports.export_loss_ratio_csv, {}, 2),
    ]:
        db.sql.clear()
        await call(db, **kwargs)
        assert len(db.sql) == count, call.__name__


async def test_decision_scan(db):
    from app.models.claim import Claim
    from app.services import pdf_service

    assert (
        await pdf_service._decision_event(db, Claim(id=uuid.uuid4()), "approved", None, None)
        is None
    )
    assert len(db.sql) == 1 and db.streams == [500]


async def test_manager_queue(db):
    actor = User(id=uuid.uuid4(), role=UserRole.manager)
    await reports.adjuster_dashboard(db, actor)
    assert len(db.sql) == 3


async def test_duplicate_notice_batch(db):
    actor, _ = seed(db, 12)
    db.session.connection().exec_driver_sql(
        "INSERT INTO notifications (id,user_id,type,related_entity_id) "
        "SELECT id,?, 'payment_overdue',id FROM premium_schedules",
        (actor.id.hex,),
    )
    db.sql.clear()
    result = await scheduler_service.check_overdue_premiums(db, today=date(2026, 1, 4))
    assert (result.marked_overdue, result.notifications, result.failed) == (22, 0, 0)
    assert sum(s.startswith("SELECT") for s in db.sql) <= 6


async def test_lapse_balance_recheck(db):
    seed(db, 12)
    db.session.connection().exec_driver_sql(
        "INSERT INTO payments (id,schedule_id,status,amount) "
        "SELECT id,id,'completed',amount_due FROM premium_schedules"
    )
    db.sql.clear()
    assert await scheduler_service._lapse_policies_past_grace(
        db, today=date(2027, 1, 1), blocked=set()
    ) == (0, [], 0)
    assert sum(s.startswith("SELECT") for s in db.sql) <= 3


async def test_customer_page(db):
    actor, _ = seed(db, 1)
    db.session.connection().exec_driver_sql(
        "INSERT INTO users (id,first_name) VALUES (?,?)", (actor.id.hex, "Maya")
    )
    db.sql.clear()
    rows, total = await customer_service.list_customers(db, page=1, per_page=5, search="may")
    assert total == 1 and rows[0].user.first_name == "Maya"
    assert len(db.sql) == 2


async def test_sweep_across_batch_boundary(db):
    insert = db.session.connection().exec_driver_sql
    insert(
        "INSERT INTO premium_schedules (id,policy_id,status,due_date,amount_due)"
        " VALUES (?,?,?,?,?)",
        [(uuid.uuid4().hex, uuid.uuid4().hex, "due", "2026-01-01", 10) for _ in range(501)],
    )
    db.sql.clear()
    result = await scheduler_service.check_overdue_premiums(db, today=date(2026, 1, 1))
    assert not result.failed
    assert sum(s.startswith("SELECT") for s in db.sql) == 4


async def test_detail_and_child_counts(db):
    from app.models.enums import DocumentOwnerType
    from app.services import chat_service, document_service

    actor, cid = seed(db, 2)
    manager = User(id=uuid.uuid4(), role=UserRole.manager)
    insert = db.session.connection().exec_driver_sql
    insert("INSERT INTO users (id,role) VALUES (?,?)", (manager.id.hex, "manager"))
    insert("INSERT INTO chat_sessions (id,user_id) VALUES (?,?)", (cid.hex, actor.id.hex))
    insert("INSERT INTO claims (id,customer_id) VALUES (?,?)", (cid.hex, cid.hex))
    insert("INSERT INTO quotes (id,customer_id) VALUES (?,?)", (cid.hex, cid.hex))
    page = dict(actor=actor, page=1, per_page=10)
    for call, kwargs, count in [
        (customer_service.get_customer, dict(customer_id=cid), 2),
        (customer_service.get_customer_by_user, dict(user_id=actor.id), 2),
        (staff_service.get_staff_user, dict(user_id=manager.id), 1),
        (staff_service.open_work, dict(user=manager), 2),
        (chat_service._get_session, dict(session_id=cid, actor=actor), 2),
        (quote_service.get_quote, dict(quote_id=cid), 1),
        (claim_service.get_claim_for, dict(claim_id=cid, actor=actor), 2),
        (claim_service.list_claims, page, 3),
        (policy_service.list_policies, page, 3),
        (quote_service.list_quotes, page, 3),
        (payment_service.list_payments, dict(actor=actor), 3),
        (document_service.list_customer_documents, dict(actor=actor, customer_id=cid), 3),
        (
            document_service.list_documents,
            dict(actor=actor, owner_id=cid, owner_type=DocumentOwnerType.customer),
            2,
        ),
        (notification_service.unread_count, dict(actor=actor), 1),
        (reports.loss_ratio_by_line, {}, 2),
    ]:
        db.sql.clear()
        await call(db, **kwargs)
        assert len(db.sql) == count, call.__name__


async def test_empty_manager_dashboard(db):
    # SQLite has no date_trunc. Only count statements on empty inputs.
    db.session.connection().connection.driver_connection.create_function(
        "date_trunc", 2, lambda unit, value: value
    )
    await reports.manager_dashboard(db)
    assert len(db.sql) == 14


async def test_declaration_streams_children(db):
    from sqlalchemy import select

    from app.models.policy import Policy
    from app.services import pdf_service

    seed(db, 2)
    policy = await db.scalar(select(Policy).where(Policy.policy_number == "1"))
    db.sql.clear()
    data = await pdf_service.build_declaration_data(db, policy)
    assert [row[0] for row in data.installments] == ["2026-01-01", "2026-01-02", "2026-01-03"]
    assert len(db.sql) == 5 and db.streams == [500, 500]
