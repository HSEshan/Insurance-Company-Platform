"""``policy_service`` reads: numbering, customer access, list filters, read models.

Runs against ``MemoryDB`` (real rows, evaluated ``WHERE``). ``billing.paid_by_schedule``
is a join, which ``MemoryDB`` doesn't evaluate, so ``to_read`` tests replace it with
a stub that records the policy id it was asked about.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.core.exceptions import ForbiddenError
from app.models.billing import PremiumSchedule
from app.models.customer import Customer
from app.models.enums import (
    PaymentFrequency,
    PolicyStatus,
    PolicyType,
    PremiumScheduleStatus,
    UserRole,
)
from app.models.policy import (
    Beneficiary,
    Policy,
    PolicyAutoDetails,
    PolicyHomeDetails,
    PolicyLifeDetails,
)
from app.schemas.policy import PolicyListItem
from app.services import billing, policy_service
from tests.memory_db import MemoryDB
from tests.test_claim_access import make_user

T0 = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)


def make_policy(
    customer_id: uuid.UUID | None = None,
    *,
    policy_type: PolicyType = PolicyType.auto,
    status: PolicyStatus = PolicyStatus.active,
    created_at: datetime = T0,
    number: str = "AUTO-2026-000001",
) -> Policy:
    return Policy(
        id=uuid.uuid4(),
        policy_number=number,
        customer_id=customer_id or uuid.uuid4(),
        quote_id=uuid.uuid4(),
        policy_type=policy_type,
        status=status,
        effective_date=date(2026, 3, 1),
        expiration_date=date(2027, 2, 28),
        annual_premium=Decimal("1200.00"),
        payment_frequency=PaymentFrequency.quarterly,
        agent_id=uuid.uuid4(),
        underwriter_id=uuid.uuid4(),
        created_at=created_at,
        updated_at=created_at,
    )


def make_customer(user_id: uuid.UUID) -> Customer:
    return Customer(id=uuid.uuid4(), user_id=user_id, date_of_birth=date(1990, 1, 1))


# --------------------------------------------------------------------------- #
# next_policy_number                                                           #
# --------------------------------------------------------------------------- #
class _SeqResult:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar_one(self) -> Any:
        return self.value


class SeqDB:
    def __init__(self, value: Any) -> None:
        self.value = value
        self.sql: list[str] = []

    async def execute(self, stmt: Any) -> _SeqResult:
        self.sql.append(str(stmt))
        return _SeqResult(self.value)


@pytest.mark.parametrize(
    ("policy_type", "sequence", "prefix"),
    [
        (PolicyType.auto, "policy_number_auto", "AUTO"),
        (PolicyType.home, "policy_number_home", "HOME"),
        (PolicyType.life, "policy_number_life", "LIFE"),
    ],
)
async def test_next_policy_number_reads_the_type_sequence(
    policy_type: PolicyType, sequence: str, prefix: str
) -> None:
    db = SeqDB(42)
    number = await policy_service.next_policy_number(db, policy_type)
    assert db.sql == [f"SELECT nextval('{sequence}')"]
    assert number == f"{prefix}-{datetime.now(UTC).year}-000042"


async def test_next_policy_number_coerces_the_sequence_value() -> None:
    # asyncpg hands back an int, but a Decimal/str from another driver still formats.
    number = await policy_service.next_policy_number(SeqDB("7"), PolicyType.auto)
    assert number.endswith("-000007")


def test_policy_number_grows_past_six_digits() -> None:
    assert policy_service.build_policy_number(PolicyType.home, 2027, 1234567) == (
        "HOME-2027-1234567"
    )


# --------------------------------------------------------------------------- #
# assert_policy_access: customers                                              #
# --------------------------------------------------------------------------- #
async def test_customer_may_open_their_own_policy() -> None:
    user = make_user(UserRole.customer)
    customer = make_customer(user.id)
    policy = make_policy(customer.id)
    assert await policy_service.assert_policy_access(MemoryDB(customer), policy, user) is None


async def test_customer_may_not_open_another_customers_policy() -> None:
    user = make_user(UserRole.customer)
    mine = make_customer(user.id)
    theirs = make_policy(uuid.uuid4())
    with pytest.raises(ForbiddenError):
        await policy_service.assert_policy_access(MemoryDB(mine), theirs, user)


async def test_customer_without_a_profile_is_forbidden() -> None:
    user = make_user(UserRole.customer)
    with pytest.raises(ForbiddenError):
        await policy_service.assert_policy_access(MemoryDB(), make_policy(), user)


# --------------------------------------------------------------------------- #
# list_policies                                                                #
# --------------------------------------------------------------------------- #
async def test_customer_without_a_profile_lists_nothing() -> None:
    db = MemoryDB(make_policy())
    rows, total = await policy_service.list_policies(
        db, make_user(UserRole.customer), page=1, per_page=20
    )
    assert rows == [] and total == 0


async def test_customer_lists_only_their_own_policies_newest_first() -> None:
    user = make_user(UserRole.customer)
    customer = make_customer(user.id)
    older = make_policy(customer.id, created_at=T0)
    newer = make_policy(customer.id, created_at=T0 + timedelta(days=1))
    stranger = make_policy(uuid.uuid4(), created_at=T0 + timedelta(days=2))
    db = MemoryDB(customer, older, newer, stranger)

    rows, total = await policy_service.list_policies(db, user, page=1, per_page=20)
    assert rows == [newer, older] and total == 2


async def test_customer_cannot_widen_the_list_with_a_customer_filter() -> None:
    user = make_user(UserRole.customer)
    customer = make_customer(user.id)
    mine = make_policy(customer.id)
    other = make_policy(uuid.uuid4())
    db = MemoryDB(customer, mine, other)

    rows, total = await policy_service.list_policies(
        db, user, page=1, per_page=20, customer_id=other.customer_id
    )
    assert rows == [mine] and total == 1


async def test_status_and_type_filters_narrow_rows_and_count() -> None:
    cid = uuid.uuid4()
    target = make_policy(cid, policy_type=PolicyType.home, status=PolicyStatus.lapsed)
    db = MemoryDB(
        target,
        make_policy(cid, policy_type=PolicyType.home, status=PolicyStatus.active),
        make_policy(cid, policy_type=PolicyType.auto, status=PolicyStatus.lapsed),
    )
    agent = make_user(UserRole.agent)

    rows, total = await policy_service.list_policies(
        db,
        agent,
        page=1,
        per_page=20,
        status=PolicyStatus.lapsed,
        policy_type=PolicyType.home,
    )
    assert rows == [target] and total == 1

    rows, total = await policy_service.list_policies(
        db, agent, page=1, per_page=20, status=PolicyStatus.lapsed
    )
    assert total == 2 and {p.policy_type for p in rows} == {PolicyType.home, PolicyType.auto}

    rows, total = await policy_service.list_policies(
        db, agent, page=1, per_page=20, policy_type=PolicyType.home
    )
    assert total == 2 and all(p.policy_type == PolicyType.home for p in rows)


async def test_list_pages_but_counts_everything() -> None:
    policies = [make_policy(created_at=T0 + timedelta(hours=i)) for i in range(5)]
    db = MemoryDB(*policies)
    agent = make_user(UserRole.manager)

    page1, total = await policy_service.list_policies(db, agent, page=1, per_page=2)
    page3, _ = await policy_service.list_policies(db, agent, page=3, per_page=2)
    assert total == 5
    assert page1 == [policies[4], policies[3]] and page3 == [policies[0]]


# --------------------------------------------------------------------------- #
# to_read / to_list_item                                                       #
# --------------------------------------------------------------------------- #
@pytest.fixture
def paid(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    box: dict[str, Any] = {"totals": {}, "asked": []}

    async def _paid(_db, policy_id):
        box["asked"].append(policy_id)
        return box["totals"]

    monkeypatch.setattr(billing, "paid_by_schedule", _paid)
    return box


def schedule(policy: Policy, due: date, amount: str) -> PremiumSchedule:
    return PremiumSchedule(
        id=uuid.uuid4(),
        policy_id=policy.id,
        due_date=due,
        amount_due=Decimal(amount),
        status=PremiumScheduleStatus.due,
        created_at=T0,
    )


async def test_auto_read_model_carries_details_and_schedule_balances(paid) -> None:
    policy = make_policy()
    auto = PolicyAutoDetails(
        id=uuid.uuid4(),
        policy_id=policy.id,
        vin="1HGCM82633A004352",
        make="Honda",
        model="Accord",
        year=2022,
        annual_mileage=9000,
        collision_deductible=Decimal("500"),
        uninsured_motorist=True,
        roadside_assistance=False,
        rental_reimbursement=True,
    )
    later = schedule(policy, date(2026, 6, 1), "300.00")
    first = schedule(policy, date(2026, 3, 1), "300.00")
    other_policy = make_policy()
    foreign = schedule(other_policy, date(2026, 1, 1), "1.00")
    paid["totals"] = {first.id: Decimal("300.00"), later.id: Decimal("120.50")}
    db = MemoryDB(policy, auto, later, first, foreign, other_policy)

    read = await policy_service.to_read(db, policy)

    assert paid["asked"] == [policy.id]
    assert read.id == policy.id and read.policy_number == policy.policy_number
    assert read.quote_id == policy.quote_id and read.agent_id == policy.agent_id
    assert read.home_details is None and read.life_details is None
    assert read.beneficiaries == []
    assert read.auto_details is not None
    assert read.auto_details["vin"] == "1HGCM82633A004352"
    assert read.auto_details["collision_deductible"] == Decimal("500")
    assert read.auto_details["rental_reimbursement"] is True
    assert set(read.auto_details) >= {"garaging_zip", "liability_limit", "coverage_type"}

    # Ordered by due date, only this policy's rows, paid/balance derived.
    assert [s.id for s in read.premium_schedules] == [first.id, later.id]
    assert read.premium_schedules[0].amount_paid == Decimal("300.00")
    assert read.premium_schedules[0].balance == Decimal("0.00")
    assert read.premium_schedules[1].amount_paid == Decimal("120.50")
    assert read.premium_schedules[1].balance == Decimal("179.50")


async def test_unpaid_installment_reads_zero_paid_and_full_balance(paid) -> None:
    policy = make_policy()
    row = schedule(policy, date(2026, 3, 1), "300.00")
    read = await policy_service.to_read(MemoryDB(policy, row), policy)
    (s,) = read.premium_schedules
    assert s.amount_paid == Decimal("0.00") and s.balance == Decimal("300.00")
    assert read.auto_details is None  # no detail row stored


async def test_home_read_model(paid) -> None:
    policy = make_policy(policy_type=PolicyType.home)
    home = PolicyHomeDetails(
        id=uuid.uuid4(),
        policy_id=policy.id,
        property_address_line1="1 Main St",
        city="Austin",
        state="TX",
        zip="78701",
        dwelling_coverage=Decimal("350000"),
        flood_coverage=True,
        earthquake_coverage=False,
        home_business_coverage=False,
    )
    read = await policy_service.to_read(MemoryDB(policy, home), policy)
    assert read.auto_details is None and read.life_details is None
    assert read.home_details is not None
    assert read.home_details["city"] == "Austin"
    assert read.home_details["dwelling_coverage"] == Decimal("350000")
    assert read.home_details["flood_coverage"] is True
    assert len(read.home_details) == 18


async def test_life_read_model_lists_primary_and_contingent_beneficiaries(paid) -> None:
    policy = make_policy(policy_type=PolicyType.life)
    life = PolicyLifeDetails(
        id=uuid.uuid4(),
        policy_id=policy.id,
        coverage_amount=Decimal("500000"),
        policy_term_years=20,
        life_type="term",
        tobacco_user=False,
        health_class="preferred",
    )
    primary = Beneficiary(
        id=uuid.uuid4(),
        policy_id=policy.id,
        full_name="Sam Lee",
        relationship_type="spouse",
        allocation_pct=Decimal("100"),
        ssn_last4="4321",
        date_of_birth=date(1990, 4, 2),
        is_contingent=False,
    )
    contingent = Beneficiary(
        id=uuid.uuid4(),
        policy_id=policy.id,
        full_name="Kit Lee",
        allocation_pct=Decimal("100"),
        is_contingent=True,
    )
    elsewhere = Beneficiary(
        id=uuid.uuid4(),
        policy_id=uuid.uuid4(),
        full_name="Not Mine",
        allocation_pct=Decimal("100"),
        is_contingent=False,
    )
    db = MemoryDB(policy, life, primary, contingent, elsewhere)

    read = await policy_service.to_read(db, policy)

    assert read.life_details == {
        "coverage_amount": Decimal("500000"),
        "policy_term_years": 20,
        "life_type": "term",
        "tobacco_user": False,
        "health_class": "preferred",
        "premium_mode": None,
    }
    names = {b.full_name: b for b in read.beneficiaries}
    assert set(names) == {"Sam Lee", "Kit Lee"}
    assert names["Sam Lee"].ssn_last4 == "4321"
    assert names["Sam Lee"].relationship_type == "spouse"
    assert names["Kit Lee"].is_contingent is True
    assert names["Kit Lee"].date_of_birth is None


async def test_cancelled_policy_read_keeps_reason_and_time(paid) -> None:
    policy = make_policy(status=PolicyStatus.cancelled)
    policy.cancellation_reason = "Customer request"
    policy.cancelled_at = T0 + timedelta(days=10)
    read = await policy_service.to_read(MemoryDB(policy), policy)
    assert read.status == PolicyStatus.cancelled
    assert read.cancellation_reason == "Customer request"
    assert read.cancelled_at == T0 + timedelta(days=10)


def test_schedule_read_never_reports_a_negative_balance() -> None:
    row = schedule(make_policy(), date(2026, 3, 1), "100.00")
    read = policy_service._schedule_read(row, Decimal("150.00"))
    assert read.amount_paid == Decimal("150.00") and read.balance == Decimal("0")
    assert read.status == PremiumScheduleStatus.due and read.due_date == date(2026, 3, 1)


def test_list_item_is_the_summary_fields() -> None:
    policy = make_policy(number="HOME-2026-000777", policy_type=PolicyType.home)
    item = policy_service.to_list_item(policy)
    assert isinstance(item, PolicyListItem)
    assert item.policy_number == "HOME-2026-000777"
    assert item.policy_type == PolicyType.home
    assert item.payment_frequency == PaymentFrequency.quarterly
    assert item.created_at == T0
    assert "agent_id" not in item.model_dump()
