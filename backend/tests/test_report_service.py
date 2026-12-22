"""Dashboards and CSV exports in ``report_service`` against a scripted session.

The aggregations are SQL the in-memory fakes can't evaluate (``GROUP BY``,
``date_trunc``, unions), so ``ScriptedDB`` hands back canned results in call order
per method and keeps every statement, letting a test check both how results are
shaped into the response and which filters were applied (by compiling the SQL).
"""

from __future__ import annotations

import csv
import io
import uuid
from collections import deque
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.core.exceptions import ForbiddenError
from app.models.enums import (
    ClaimStatus,
    ClaimType,
    PaymentStatus,
    PaymentType,
    PolicyStatus,
    PolicyType,
    PremiumScheduleStatus,
    UserRole,
)
from app.services import report_service as rs

TODAY = date(2026, 8, 20)


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalars(self) -> _Result:
        return self


class ScriptedDB:
    def __init__(
        self,
        *,
        scalar: list[Any] | None = None,
        execute: list[list[Any]] | None = None,
        scalars: list[list[Any]] | None = None,
    ) -> None:
        self._scalar = deque(scalar or [])
        self._execute = deque(execute or [])
        self._scalars = deque(scalars or [])
        self.statements: list[str] = []

    def _log(self, stmt: Any) -> None:
        self.statements.append(
            str(stmt.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
        )

    async def scalar(self, stmt: Any) -> Any:
        self._log(stmt)
        return self._scalar.popleft()

    async def execute(self, stmt: Any) -> _Result:
        self._log(stmt)
        return _Result(self._execute.popleft())

    async def scalars(self, stmt: Any) -> _Result:
        self._log(stmt)
        return _Result(self._scalars.popleft())

    def drained(self) -> bool:
        return not (self._scalar or self._execute or self._scalars)


def _actor(role: UserRole) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), role=role)


def _parse(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text)))


# --------------------------------------------------------------------------- #
# Pure helpers                                                                 #
# --------------------------------------------------------------------------- #
def test_money_rounds_half_up_and_treats_none_as_zero() -> None:
    assert rs._money(None) == Decimal("0.00")
    assert rs._money(0) == Decimal("0.00")
    assert rs._money(Decimal("1.005")) == Decimal("1.01")
    assert rs._money(2.5) == Decimal("2.50")
    assert rs._money("10") == Decimal("10.00")


def test_days_between_mixes_dates_and_datetimes() -> None:
    assert rs._days_between(date(2026, 1, 1), date(2026, 1, 11)) == 10.0
    # Aware datetimes are compared on their UTC date.
    late = datetime(2026, 1, 1, 23, 30, tzinfo=UTC) + timedelta(hours=1)
    assert rs._days_between(datetime(2026, 1, 1, 12, tzinfo=UTC), late) == 1.0
    # Naive datetimes use their own date.
    assert rs._days_between(datetime(2026, 1, 1, 23), date(2026, 1, 3)) == 2.0
    assert rs._days_between(date(2026, 1, 3), datetime(2026, 1, 1)) == -2.0


def test_activity_summary_appends_a_status_change() -> None:
    def row(new_value: Any) -> Any:
        return SimpleNamespace(action="policy.update", new_value=new_value)

    assert rs._activity_summary(row({"status": "active"})) == "policy.update → active"
    assert rs._activity_summary(row({"status": ""})) == "policy.update"
    assert rs._activity_summary(row({"premium": 1})) == "policy.update"
    assert rs._activity_summary(row(None)) == "policy.update"
    assert rs._activity_summary(row(["status"])) == "policy.update"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("=1+1", "'=1+1"),
        ("+1", "'+1"),
        ("-1", "'-1"),
        ("@x", "'@x"),
        ("\tx", "'\tx"),
        ("\rx", "'\rx"),
        ("plain", "plain"),
        ("", ""),
        (-1, -1),
        (Decimal("-2.50"), Decimal("-2.50")),
        (None, None),
    ],
)
def test_csv_cell(value: Any, expected: Any) -> None:
    assert rs._csv_cell(value) == expected


def _claim(status: ClaimStatus, **overrides: Any) -> Any:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "claim_number": "CLM-1",
        "status": status,
        "fraud_flag": False,
        "estimated_damage": Decimal("500.00"),
        "created_at": datetime(2026, 8, 10, 9, tzinfo=UTC),
        "updated_at": datetime(2026, 8, 15, 9, tzinfo=UTC),
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def test_queue_item_counts_age_and_info_request_deadline() -> None:
    item = rs._to_queue_item(_claim(ClaimStatus.info_requested), TODAY)
    assert item.age_days == 10
    # 14 days from the last update (Aug 15) is Aug 29: 9 days left on Aug 20.
    assert item.days_info_remaining == 9

    overdue = rs._to_queue_item(
        _claim(ClaimStatus.info_requested, updated_at=datetime(2026, 8, 1, tzinfo=UTC)),
        TODAY,
    )
    assert overdue.days_info_remaining == -5

    other = rs._to_queue_item(_claim(ClaimStatus.investigating), TODAY)
    assert other.days_info_remaining is None


# --------------------------------------------------------------------------- #
# Manager                                                                      #
# --------------------------------------------------------------------------- #
async def test_manager_dashboard_shapes_every_kpi() -> None:
    agent_id = uuid.uuid4()
    db = ScriptedDB(
        scalar=[
            7,  # active policies
            3,  # new this month
            None,  # new last month (no rows -> 0)
            4,  # open claims
            Decimal("1000"),  # premium 12m
            Decimal("250"),  # payouts 12m
            Decimal("99.999"),  # premium MTD
            None,  # target MTD
            2,  # overdue installments
        ],
        execute=[
            [(PolicyType.auto, 5), (PolicyType.home, 2)],
            [
                (datetime(2026, 8, 1), 2),
                (datetime(2026, 8, 1), 1),
                (None, 9),
                (date(2025, 9, 1), 4),
            ],
            [
                (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 4, tzinfo=UTC)),
                (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)),
            ],
            [(agent_id, "Ann", "", 4, Decimal("4800"))],
            [(ClaimStatus.info_requested, 3), (ClaimStatus.paid, 1)],
        ],
    )

    dash = await rs.manager_dashboard(db, today=TODAY)  # type: ignore[arg-type]

    assert db.drained()
    assert dash.active_policies_total == 7
    assert [(n.key, n.label, n.count) for n in dash.active_policies_by_type] == [
        ("auto", "Auto", 5),
        ("home", "Home", 2),
    ]
    assert dash.new_policies_this_month == 3
    assert dash.new_policies_last_month == 0
    spark = {m.month: m.count for m in dash.new_policies_sparkline}
    assert len(dash.new_policies_sparkline) == 12
    assert spark["2026-08"] == 3  # two rows for the same month add up
    assert spark["2025-09"] == 4
    assert sum(spark.values()) == 7  # the NULL month is skipped
    assert dash.open_claims == 4
    assert dash.avg_days_to_close == 2.0
    assert dash.loss_ratio_12m == Decimal("0.2500")
    assert dash.premium_collected_mtd == Decimal("100.00")
    assert dash.premium_target_mtd == Decimal("0.00")
    (agent,) = dash.top_agents
    assert agent.agent_name == "Ann"  # no trailing space for a blank last name
    assert agent.annual_premium == Decimal("4800.00")
    assert [(n.key, n.label) for n in dash.claims_by_status] == [
        ("info_requested", "info requested"),
        ("paid", "paid"),
    ]
    assert dash.payments_overdue == 2


async def test_manager_dashboard_with_no_data() -> None:
    db = ScriptedDB(scalar=[None] * 9, execute=[[], [], [], [], []])
    dash = await rs.manager_dashboard(db, today=TODAY)  # type: ignore[arg-type]
    assert dash.active_policies_total == 0
    assert dash.avg_days_to_close is None
    assert dash.loss_ratio_12m is None
    assert all(m.count == 0 for m in dash.new_policies_sparkline)
    assert dash.top_agents == [] and dash.claims_by_status == []


# --------------------------------------------------------------------------- #
# Agent                                                                        #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("role", [UserRole.customer, UserRole.adjuster])
async def test_agent_dashboard_is_forbidden_for_other_roles(role: UserRole) -> None:
    with pytest.raises(ForbiddenError):
        await rs.agent_dashboard(ScriptedDB(), _actor(role), today=TODAY)  # type: ignore[arg-type]


async def test_agent_dashboard_counts_and_activity() -> None:
    actor = _actor(UserRole.agent)
    created = datetime(2026, 8, 19, tzinfo=UTC)
    activity = [
        SimpleNamespace(
            id=uuid.uuid4(),
            action="policy.status_changed",
            entity_type="policy",
            entity_id=uuid.uuid4(),
            created_at=created,
            new_value={"status": "cancelled"},
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            action="quote.created",
            entity_type="quote",
            entity_id=uuid.uuid4(),
            created_at=created,
            new_value=None,
        ),
    ]
    db = ScriptedDB(scalar=[12, 2, 9, None, 1], execute=[activity])

    dash = await rs.agent_dashboard(db, actor, today=TODAY)  # type: ignore[arg-type]

    assert db.drained()
    assert dash.customers_total == 12
    assert dash.customers_new_this_month == 2
    assert dash.policies_active == 9
    assert dash.policies_expiring_30d == 0
    assert dash.pending_quote_approvals == 1
    assert [a.summary for a in dash.recent_activity] == [
        "policy.status_changed → cancelled",
        "quote.created",
    ]
    # The expiring window runs from today to today + 30 days.
    expiring_sql = db.statements[3]
    assert "expiration_date >=" in expiring_sql and "expiration_date <=" in expiring_sql
    assert "LIMIT" in db.statements[-1]


# --------------------------------------------------------------------------- #
# Adjuster                                                                     #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("role", [UserRole.customer, UserRole.agent])
async def test_adjuster_dashboard_is_forbidden_for_other_roles(role: UserRole) -> None:
    with pytest.raises(ForbiddenError):
        await rs.adjuster_dashboard(ScriptedDB(), _actor(role), today=TODAY)  # type: ignore[arg-type]


def _adjuster_db(queue: list[Any]) -> ScriptedDB:
    closed = [(datetime(2026, 8, 1, tzinfo=UTC), datetime(2026, 8, 5, tzinfo=UTC))]
    return ScriptedDB(scalar=[3], execute=[queue, closed, closed])


async def test_adjuster_sees_only_their_queue_and_personal_average() -> None:
    actor = _actor(UserRole.adjuster)
    queue = [_claim(ClaimStatus.info_requested), _claim(ClaimStatus.investigating)]
    db = _adjuster_db(queue)

    dash = await rs.adjuster_dashboard(db, actor, today=TODAY)  # type: ignore[arg-type]

    assert db.drained()
    assert len(dash.assigned_queue) == 2
    assert [c.status for c in dash.awaiting_info] == [ClaimStatus.info_requested]
    assert dash.avg_days_to_resolution_personal == 4.0
    assert dash.avg_days_to_resolution_team == 4.0
    assert dash.claims_closed_this_month == 3
    queue_sql, personal_sql, team_sql, closed_sql = db.statements
    assert "claims.adjuster_id =" in queue_sql
    assert "claims.adjuster_id =" in personal_sql
    assert "claims.adjuster_id =" not in team_sql
    assert "claims.adjuster_id =" in closed_sql


@pytest.mark.parametrize("role", [UserRole.manager, UserRole.super_admin])
async def test_manager_sees_the_whole_adjuster_queue(role: UserRole) -> None:
    db = _adjuster_db([])
    dash = await rs.adjuster_dashboard(db, _actor(role), today=TODAY)  # type: ignore[arg-type]
    assert dash.assigned_queue == [] and dash.awaiting_info == []
    assert all("claims.adjuster_id =" not in sql for sql in db.statements)


# --------------------------------------------------------------------------- #
# Customer                                                                     #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("role", [UserRole.agent, UserRole.manager])
async def test_customer_dashboard_is_forbidden_for_staff(role: UserRole) -> None:
    with pytest.raises(ForbiddenError):
        await rs.customer_dashboard(ScriptedDB(), _actor(role))  # type: ignore[arg-type]


async def test_customer_dashboard_without_a_customer_profile_is_empty() -> None:
    db = ScriptedDB(scalar=[None])
    dash = await rs.customer_dashboard(db, _actor(UserRole.customer))  # type: ignore[arg-type]
    assert db.drained()
    assert dash.active_policies == [] and dash.open_claims == []
    assert dash.recent_payments == [] and dash.unread_notifications == 0


async def test_customer_dashboard_cards() -> None:
    customer = SimpleNamespace(id=uuid.uuid4())
    with_due = SimpleNamespace(
        id=uuid.uuid4(),
        policy_number="AUTO-1",
        policy_type=PolicyType.auto,
        status=PolicyStatus.active,
    )
    no_due = SimpleNamespace(
        id=uuid.uuid4(),
        policy_number="HOME-1",
        policy_type=PolicyType.home,
        status=PolicyStatus.active,
    )
    installment = SimpleNamespace(
        due_date=date(2026, 9, 1),
        amount_due=Decimal("100.00"),
        status=PremiumScheduleStatus.upcoming,
    )
    claim = SimpleNamespace(
        id=uuid.uuid4(),
        claim_number="CLM-9",
        status=ClaimStatus.submitted,
        incident_date=date(2026, 8, 1),
        estimated_damage=None,
    )
    payment = SimpleNamespace(
        id=uuid.uuid4(),
        amount=Decimal("100.00"),
        status=PaymentStatus.completed,
        payment_type=PaymentType.premium,
        processed_at=datetime(2026, 8, 1, tzinfo=UTC),
        reference_number="PAY-1",
    )
    db = ScriptedDB(
        scalar=[customer, installment, None, 4],
        scalars=[[with_due, no_due], [claim], [payment]],
    )

    dash = await rs.customer_dashboard(db, _actor(UserRole.customer))  # type: ignore[arg-type]

    assert db.drained()
    first, second = dash.active_policies
    assert (first.status, first.next_payment_date, first.next_payment_amount) == (
        "active",
        date(2026, 9, 1),
        Decimal("100.00"),
    )
    assert second.next_payment_date is None and second.next_payment_amount is None
    assert dash.open_claims[0].claim_number == "CLM-9"
    assert dash.recent_payments[0].status == "completed"
    assert dash.recent_payments[0].payment_type == "premium"
    assert dash.unread_notifications == 4


# --------------------------------------------------------------------------- #
# Loss ratio and CSV exports                                                   #
# --------------------------------------------------------------------------- #
async def test_loss_ratio_by_line_covers_every_policy_type() -> None:
    db = ScriptedDB(
        execute=[
            [(PolicyType.auto, Decimal("2000")), (PolicyType.home, 0)],
            [(PolicyType.auto, Decimal("500")), (PolicyType.life, Decimal("50"))],
        ]
    )
    rows = await rs.loss_ratio_by_line(db, today=TODAY)  # type: ignore[arg-type]
    by_type = {r.policy_type: r for r in rows}
    assert [r.policy_type for r in rows] == list(PolicyType)
    assert by_type[PolicyType.auto].loss_ratio == Decimal("0.2500")
    assert by_type[PolicyType.home].premium_collected == Decimal("0.00")
    assert by_type[PolicyType.home].loss_ratio is None
    # Payouts with no premium in the window: no ratio rather than a division error.
    assert by_type[PolicyType.life].claims_paid == Decimal("50.00")
    assert by_type[PolicyType.life].loss_ratio is None


async def test_export_loss_ratio_csv_leaves_missing_ratios_blank() -> None:
    db = ScriptedDB(execute=[[(PolicyType.auto, Decimal("100"))], []])
    data = _parse(await rs.export_loss_ratio_csv(db))  # type: ignore[arg-type]
    assert data[0] == ["policy_type", "premium_collected", "claims_paid", "loss_ratio"]
    assert data[1] == ["auto", "100.00", "0.00", "0.0000"]
    assert data[2][3] == "" and data[3][3] == ""


def _claim_row(**overrides: Any) -> Any:
    fields: dict[str, Any] = {
        "claim_number": "CLM-2026-000001",
        "status": ClaimStatus.approved,
        "claim_type": ClaimType.auto_collision,
        "incident_date": date(2026, 7, 1),
        "reported_date": date(2026, 7, 2),
        "estimated_damage": Decimal("1200.00"),
        "approved_amount": Decimal("1000.00"),
        "final_payout": None,
        "fraud_flag": True,
        "policy_number": "AUTO-2026-000001",
        "policy_type": PolicyType.auto,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


async def test_export_claims_summary_csv_rows_and_filters() -> None:
    db = ScriptedDB(execute=[[_claim_row(), _claim_row(claim_number="-1+1")]])
    text = await rs.export_claims_summary_csv(
        db,  # type: ignore[arg-type]
        date_from=date(2026, 7, 1),
        date_to=date(2026, 7, 31),
        status=ClaimStatus.approved,
    )
    data = _parse(text)
    assert data[0][0] == "claim_number" and len(data[0]) == 11
    assert data[1] == [
        "CLM-2026-000001",
        "approved",
        "auto_collision",
        "2026-07-01",
        "2026-07-02",
        "1200.00",
        "1000.00",
        "",
        "True",
        "AUTO-2026-000001",
        "auto",
    ]
    assert data[2][0] == "'-1+1"
    (sql,) = db.statements
    assert "claims.reported_date >=" in sql
    assert "claims.reported_date <=" in sql
    assert "claims.status =" in sql
    assert "LIMIT" in sql


async def test_export_claims_summary_csv_without_filters() -> None:
    db = ScriptedDB(execute=[[]])
    data = _parse(await rs.export_claims_summary_csv(db))  # type: ignore[arg-type]
    assert len(data) == 1
    (sql,) = db.statements
    assert "reported_date >=" not in sql and "claims.status =" not in sql


async def test_export_billing_summary_csv() -> None:
    db = ScriptedDB(
        execute=[
            [
                (
                    "HOME-2026-000001",
                    PolicyType.home,
                    PolicyStatus.active,
                    date(2026, 8, 5),
                    Decimal("110.00"),
                    PremiumScheduleStatus.overdue,
                )
            ]
        ]
    )
    data = _parse(await rs.export_billing_summary_csv(db, today=TODAY))  # type: ignore[arg-type]
    assert data == [
        [
            "policy_number",
            "policy_type",
            "policy_status",
            "due_date",
            "amount_due",
            "schedule_status",
        ],
        ["HOME-2026-000001", "home", "active", "2026-08-05", "110.00", "overdue"],
    ]


async def test_export_agent_production_csv() -> None:
    agent_id = uuid.uuid4()
    db = ScriptedDB(execute=[[(agent_id, "=Ann", "Lee", 3, Decimal("1234.5"))]])
    data = _parse(await rs.export_agent_production_csv(db))  # type: ignore[arg-type]
    assert data[1] == [str(agent_id), "'=Ann Lee", "3", "1234.50"]
    assert "LIMIT" in db.statements[0]


async def test_customer_policy_history_without_an_agent() -> None:
    row = (
        "LIFE-2026-000001",
        PolicyType.life,
        PolicyStatus.expired,
        date(2025, 1, 1),
        date(2026, 1, 1),
        Decimal("300.00"),
        None,
        None,
    )
    db = ScriptedDB(execute=[[row]])
    data = _parse(await rs.export_customer_policy_history_csv(db, uuid.uuid4()))  # type: ignore[arg-type]
    assert data[1] == [
        "LIFE-2026-000001",
        "life",
        "expired",
        "2025-01-01",
        "2026-01-01",
        "300.00",
        "",
    ]


async def test_loss_windows_include_exactly_twelve_calendar_months() -> None:
    class Capture(ScriptedDB):
        def _log(self, stmt: Any) -> None:
            self.statements.append(
                str(
                    stmt.compile(
                        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                    )
                )
            )

    db = Capture(scalar=[None] * 9, execute=[[] for _ in range(7)])
    today = date(2024, 2, 29)
    await rs.manager_dashboard(db, today=today)
    await rs.loss_ratio_by_line(db, today=today)
    payments = [s for s in db.statements if "processed_at" in s]
    assert len(payments) == 5
    assert sum("2023-03-01" in s for s in payments) == 4
    assert all("2024-03-01" in s for s in payments)
