"""Policy bind, cancel and reinstate (specs.md §6.4).

``bind_quote`` turns an approved quote into an active policy with a premium
schedule; ``cancel_policy`` ends an active or lapsed policy with an audited
reason; ``reinstate_policy`` brings a lapsed policy back. The spec's money and
money rule for cancellation (final accounting) is not implemented; that test
is a strict xfail. The 30-day reinstatement window is enforced.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.exceptions import AppError, NotFoundError
from app.models.audit import AuditLog
from app.models.billing import PremiumSchedule
from app.models.enums import (
    PaymentFrequency,
    PolicyStatus,
    PolicyType,
    PremiumScheduleStatus,
    QuoteStatus,
    UserRole,
)
from app.models.policy import (
    Beneficiary,
    Policy,
    PolicyAutoDetails,
    PolicyHomeDetails,
    PolicyLifeDetails,
)
from app.models.quote import Quote
from app.services import notification_service, policy_service
from tests.memory_db import MemoryDB
from tests.test_claim_access import make_user


class Notices:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.queued: list[uuid.UUID] = []

    async def notify_customer(self, _db, customer_id, **kw):
        note = SimpleNamespace(id=uuid.uuid4(), customer_id=customer_id, **kw)
        self.sent.append({"customer_id": customer_id, **kw, "id": note.id})
        return note


@pytest.fixture(autouse=True)
def notices(monkeypatch: pytest.MonkeyPatch) -> Notices:
    box = Notices()
    monkeypatch.setattr(notification_service, "notify_customer", box.notify_customer)
    monkeypatch.setattr(notification_service, "queue_email", box.queued.append)

    async def _number(_db, policy_type: PolicyType) -> str:
        return policy_service.build_policy_number(policy_type, 2026, 4201)

    monkeypatch.setattr(policy_service, "next_policy_number", _number)
    return box


def make_policy(
    status: PolicyStatus = PolicyStatus.active,
    *,
    cancelled_at: datetime | None = None,
    reason: str | None = None,
) -> Policy:
    return Policy(
        id=uuid.uuid4(),
        policy_number="AUTO-2026-000321",
        customer_id=uuid.uuid4(),
        policy_type=PolicyType.auto,
        status=status,
        effective_date=date.today() - timedelta(days=120),
        expiration_date=date.today() + timedelta(days=245),
        annual_premium=Decimal("1200.00"),
        payment_frequency=PaymentFrequency.monthly,
        cancellation_reason=reason,
        cancelled_at=cancelled_at,
    )


def audits(db: MemoryDB) -> list[AuditLog]:
    return db.added_of(AuditLog)


# --------------------------------------------------------------------------- #
# cancel_policy                                                                #
# --------------------------------------------------------------------------- #
async def test_cancel_unknown_policy_is_404() -> None:
    with pytest.raises(NotFoundError) as exc:
        await policy_service.cancel_policy(
            MemoryDB(), uuid.uuid4(), "Customer request", make_user(UserRole.agent)
        )
    assert exc.value.code == "POLICY_NOT_FOUND"


@pytest.mark.parametrize(
    "status",
    [
        PolicyStatus.cancelled,
        PolicyStatus.expired,
        PolicyStatus.draft,
        PolicyStatus.under_review,
    ],
)
async def test_only_active_or_lapsed_policies_can_be_cancelled(
    status: PolicyStatus, notices: Notices
) -> None:
    pol = make_policy(status, reason="earlier")
    db = MemoryDB(pol)
    with pytest.raises(AppError) as exc:
        await policy_service.cancel_policy(db, pol.id, "again", make_user(UserRole.manager))
    assert exc.value.code == "INVALID_POLICY_STATUS" and exc.value.status_code == 409
    assert pol.status == status and pol.cancellation_reason == "earlier"
    assert db.commits == 0 and audits(db) == [] and notices.sent == []


@pytest.mark.parametrize("status", [PolicyStatus.active, PolicyStatus.lapsed])
async def test_cancel_records_reason_audit_and_customer_notice(
    status: PolicyStatus, notices: Notices
) -> None:
    pol = make_policy(status)
    actor = make_user(UserRole.agent)
    db = MemoryDB(pol)
    before = datetime.now(UTC)

    result = await policy_service.cancel_policy(db, pol.id, "Non-payment", actor)

    assert result is pol
    assert pol.status == PolicyStatus.cancelled
    assert pol.cancellation_reason == "Non-payment"
    assert pol.cancelled_at is not None and pol.cancelled_at >= before
    (entry,) = audits(db)
    assert entry.action == "policy.status_changed"
    assert entry.entity_id == pol.id and entry.actor_id == actor.id
    assert entry.old_value == {"status": status.value}
    assert entry.new_value == {"status": "cancelled", "reason": "Non-payment"}
    assert db.commits == 1
    (note,) = notices.sent
    assert note["customer_id"] == pol.customer_id
    assert "Non-payment" in note["body"] and pol.policy_number in note["body"]
    # The email is queued only after the commit, for the notice just written.
    assert notices.queued == [note["id"]]


async def test_cancel_without_a_customer_user_queues_no_email(
    notices: Notices, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _nobody(*_a, **_k):
        return None

    monkeypatch.setattr(notification_service, "notify_customer", _nobody)
    pol = make_policy()
    await policy_service.cancel_policy(MemoryDB(pol), pol.id, "x", make_user(UserRole.agent))
    assert pol.status == PolicyStatus.cancelled
    assert notices.queued == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="BUG: specs.md §6.4 'Cancellation generates final accounting, pro-rated refund "
    "calculation' - cancel_policy (policy_service.py:370-406) only flips the status; "
    "future unpaid installments stay upcoming/due, so the nightly sweep later marks "
    "them overdue on a cancelled policy and no refund is computed. Branch "
    "overseer/cancel-refund (held) implements this.",
)
async def test_cancel_closes_the_unpaid_future_installments() -> None:
    pol = make_policy()
    past = PremiumSchedule(
        id=uuid.uuid4(),
        policy_id=pol.id,
        due_date=date.today() - timedelta(days=20),
        amount_due=Decimal("100.00"),
        status=PremiumScheduleStatus.paid,
    )
    future = [
        PremiumSchedule(
            id=uuid.uuid4(),
            policy_id=pol.id,
            due_date=date.today() + timedelta(days=10 + 30 * i),
            amount_due=Decimal("100.00"),
            status=PremiumScheduleStatus.upcoming,
        )
        for i in range(3)
    ]
    db = MemoryDB(pol, past, *future)
    agent = make_user(UserRole.agent)
    await policy_service.cancel_policy(db, pol.id, "Customer request", agent)
    assert past.status == PremiumScheduleStatus.paid
    assert [s.status for s in future] == [PremiumScheduleStatus.waived] * 3


# --------------------------------------------------------------------------- #
# reinstate_policy                                                             #
# --------------------------------------------------------------------------- #
async def test_reinstate_unknown_policy_is_404() -> None:
    with pytest.raises(NotFoundError):
        await policy_service.reinstate_policy(
            MemoryDB(), uuid.uuid4(), make_user(UserRole.manager)
        )


@pytest.mark.parametrize(
    "status",
    [PolicyStatus.active, PolicyStatus.cancelled, PolicyStatus.expired, PolicyStatus.draft],
)
async def test_only_lapsed_policies_can_be_reinstated(status: PolicyStatus) -> None:
    # Note: the endpoint's OpenAPI text says "lapsed or cancelled"; the service
    # (and specs.md §6.4) allow lapsed only.
    pol = make_policy(status, reason="kept")
    db = MemoryDB(pol)
    with pytest.raises(AppError) as exc:
        await policy_service.reinstate_policy(db, pol.id, make_user(UserRole.manager))
    assert exc.value.code == "INVALID_POLICY_STATUS" and exc.value.status_code == 409
    assert pol.status == status and pol.cancellation_reason == "kept"
    assert db.commits == 0 and audits(db) == []


async def test_reinstate_within_the_window_reactivates_and_audits() -> None:
    lapsed_at = datetime.now(UTC) - timedelta(days=5)
    pol = make_policy(
        PolicyStatus.lapsed, cancelled_at=lapsed_at, reason="Non-payment: installment due"
    )
    actor = make_user(UserRole.manager)
    db = MemoryDB(pol)

    result = await policy_service.reinstate_policy(db, pol.id, actor)

    assert result is pol
    assert pol.status == PolicyStatus.active
    assert pol.cancellation_reason is None and pol.cancelled_at is None
    (entry,) = audits(db)
    assert entry.action == "policy.status_changed" and entry.actor_id == actor.id
    assert entry.old_value == {"status": "lapsed"}
    assert entry.new_value == {"status": "active", "reason": "reinstated"}
    assert db.commits == 1


def _days_ago(days: int) -> datetime:
    """A lapse time ``days`` UTC calendar days before today (noon, so the
    calendar day is stable however the test clock and the service's differ)."""
    today = datetime.now(UTC).date() - timedelta(days=days)
    return datetime(today.year, today.month, today.day, 12, tzinfo=UTC)


@pytest.mark.parametrize("days", [0, 1, 29, 30])
async def test_reinstate_is_allowed_through_day_30_of_the_lapse(days: int) -> None:
    pol = make_policy(PolicyStatus.lapsed, cancelled_at=_days_ago(days), reason="lapsed")
    db = MemoryDB(pol)
    await policy_service.reinstate_policy(db, pol.id, make_user(UserRole.manager))
    assert pol.status == PolicyStatus.active
    assert db.commits == 1 and len(audits(db)) == 1


@pytest.mark.parametrize("days", [31, 45, 400])
async def test_reinstate_after_the_30_day_window_is_refused(days: int) -> None:
    lapsed_at = _days_ago(days)
    pol = make_policy(PolicyStatus.lapsed, cancelled_at=lapsed_at, reason="lapsed")
    db = MemoryDB(pol)
    with pytest.raises(AppError) as exc:
        await policy_service.reinstate_policy(db, pol.id, make_user(UserRole.manager))
    assert exc.value.status_code == 409
    assert exc.value.code == "REINSTATEMENT_WINDOW_CLOSED"
    assert exc.value.details == {
        "lapsed_at": lapsed_at.isoformat(),
        "days_lapsed": days,
        "window_days": 30,
    }
    assert pol.status == PolicyStatus.lapsed
    assert pol.cancelled_at == lapsed_at and pol.cancellation_reason == "lapsed"
    assert db.commits == 0 and audits(db) == []


async def test_reinstate_window_reads_a_naive_lapse_time_as_utc() -> None:
    lapsed_at = _days_ago(31).replace(tzinfo=None)
    pol = make_policy(PolicyStatus.lapsed, cancelled_at=lapsed_at)
    with pytest.raises(AppError) as exc:
        await policy_service.reinstate_policy(
            MemoryDB(pol), pol.id, make_user(UserRole.manager)
        )
    assert exc.value.code == "REINSTATEMENT_WINDOW_CLOSED"


async def test_lapsed_policy_without_a_lapse_time_is_not_refused_on_the_window() -> None:
    # Legacy/seeded lapsed rows (scripts/seed_expanded.py) carry no cancelled_at,
    # so there is no lapse date to measure from.
    pol = make_policy(PolicyStatus.lapsed, cancelled_at=None)
    db = MemoryDB(pol)
    await policy_service.reinstate_policy(db, pol.id, make_user(UserRole.manager))
    assert pol.status == PolicyStatus.active


# --------------------------------------------------------------------------- #
# bind_quote                                                                   #
# --------------------------------------------------------------------------- #
AUTO_DETAILS = {
    "vin": "1HGCM82633A004352",
    "make": "Honda",
    "model": "Accord",
    "year": 2022,
    "uninsured_motorist": True,
}
HOME_DETAILS = {"city": "Austin", "state": "TX", "zip": "78701", "flood_coverage": True}
LIFE_DETAILS = {
    "coverage_amount": "500000",
    "policy_term_years": 20,
    "beneficiaries": [
        {
            "full_name": "Sam Lee",
            "relationship": "spouse",
            "allocation_pct": "100",
            "date_of_birth": "1990-04-02",
        },
        {
            "full_name": "Kit Lee",
            "relationship": "child",
            "allocation_pct": "100",
            "is_contingent": True,
        },
    ],
}


def make_quote(
    policy_type: PolicyType = PolicyType.auto,
    *,
    status: QuoteStatus = QuoteStatus.approved,
    premium: str | None = "1200.00",
    effective: date | None = None,
    expiry: date | None = None,
    details: dict | None = None,
    agent_id: uuid.UUID | None = None,
) -> Quote:
    default = {
        PolicyType.auto: AUTO_DETAILS,
        PolicyType.home: HOME_DETAILS,
        PolicyType.life: LIFE_DETAILS,
    }[policy_type]
    return Quote(
        id=uuid.uuid4(),
        customer_id=uuid.uuid4(),
        policy_type=policy_type,
        status=status,
        quoted_premium=Decimal(premium) if premium is not None else None,
        effective_date=effective or date.today(),
        expiry_date=expiry,
        policy_details=default if details is None else details,
        agent_id=agent_id,
        underwriter_id=uuid.uuid4(),
    )


async def test_bind_unknown_quote_is_404() -> None:
    with pytest.raises(NotFoundError) as exc:
        await policy_service.bind_quote(MemoryDB(), uuid.uuid4(), make_user(UserRole.agent))
    assert exc.value.code == "QUOTE_NOT_FOUND"


@pytest.mark.parametrize(
    "status",
    [
        QuoteStatus.draft,
        QuoteStatus.pending_review,
        QuoteStatus.rejected,
        QuoteStatus.bound,
        QuoteStatus.expired,
    ],
)
async def test_only_approved_quotes_bind(status: QuoteStatus) -> None:
    quote = make_quote(status=status)
    db = MemoryDB(quote)
    with pytest.raises(AppError) as exc:
        await policy_service.bind_quote(db, quote.id, make_user(UserRole.agent))
    assert exc.value.code == "QUOTE_NOT_APPROVED" and exc.value.status_code == 409
    assert db.rows(Policy) == []
    assert quote.status == status


async def test_an_expired_quote_is_marked_expired_and_refused(monkeypatch) -> None:
    class LocalDate(date):
        @classmethod
        def today(cls):
            return datetime.now(UTC).date() - timedelta(days=1)

    monkeypatch.setattr(policy_service, "date", LocalDate, raising=False)
    quote = make_quote(expiry=datetime.now(UTC).date() - timedelta(days=1))
    db = MemoryDB(quote)
    with pytest.raises(AppError) as exc:
        await policy_service.bind_quote(db, quote.id, make_user(UserRole.agent))
    assert exc.value.code == "QUOTE_EXPIRED"
    assert quote.status == QuoteStatus.expired
    [event] = audits(db)
    assert event.entity_id == quote.id and event.new_value == {"status": "expired"}
    assert event.old_value == {"status": "approved"}
    assert db.commits == 1  # the expiry is persisted even though the bind fails
    assert db.rows(Policy) == []


@pytest.mark.parametrize("entity", ["policy", "quote"])
async def test_bind_events(entity):
    quote = make_quote()
    db = MemoryDB(quote)
    agent = make_user(UserRole.agent)
    policy = await policy_service.bind_quote(db, quote.id, agent)
    [event] = [e for e in audits(db) if e.entity_type == entity]
    assert (event.actor_id, event.actor_role) == (agent.id, agent.role)
    assert event.entity_id == (policy.id if entity == "policy" else quote.id)
    assert event.new_value["status"] == ("active" if entity == "policy" else "bound")
    assert db.commits == 1


async def test_a_quote_expiring_today_still_binds() -> None:
    quote = make_quote(expiry=datetime.now(UTC).date())
    db = MemoryDB(quote)
    policy = await policy_service.bind_quote(db, quote.id, make_user(UserRole.agent))
    assert policy.status == PolicyStatus.active


@pytest.mark.parametrize(
    "overrides",
    [{"premium": None}, {"details": {}}],
    ids=["no-premium", "no-details"],
)
async def test_incomplete_quotes_do_not_bind(overrides: dict) -> None:
    quote = make_quote(**overrides)
    db = MemoryDB(quote)
    with pytest.raises(AppError) as exc:
        await policy_service.bind_quote(db, quote.id, make_user(UserRole.agent))
    assert exc.value.code == "QUOTE_INCOMPLETE"
    assert db.rows(Policy) == [] and quote.status == QuoteStatus.approved


async def test_bind_creates_an_active_policy_with_a_full_premium_schedule(
    notices: Notices,
) -> None:
    effective = datetime.now(UTC).date() - timedelta(days=40)
    quote = make_quote(premium="1000.00", effective=effective)
    agent = make_user(UserRole.agent)
    db = MemoryDB(quote)

    policy = await policy_service.bind_quote(
        db, quote.id, agent, payment_frequency=PaymentFrequency.monthly
    )

    assert policy.policy_number == "AUTO-2026-004201"
    assert policy.status == PolicyStatus.active
    assert policy.customer_id == quote.customer_id and policy.quote_id == quote.id
    assert policy.effective_date == effective
    assert policy.expiration_date == policy_service._add_months(effective, 12) - timedelta(1)
    assert policy.annual_premium == Decimal("1000.00")
    assert policy.agent_id == agent.id
    assert policy.underwriter_id == quote.underwriter_id
    assert quote.status == QuoteStatus.bound
    assert db.commits == 1

    schedules = sorted(db.rows(PremiumSchedule), key=lambda s: s.due_date)
    assert len(schedules) == 12
    assert all(s.policy_id == policy.id for s in schedules)
    assert sum(s.amount_due for s in schedules) == Decimal("1000.00")
    assert schedules[-1].amount_due == Decimal("83.37")  # absorbs the rounding
    today = datetime.now(UTC).date()
    for s in schedules:
        expected = PremiumScheduleStatus.due if s.due_date <= today else (
            PremiumScheduleStatus.upcoming
        )
        assert s.status == expected
    assert schedules[0].status == PremiumScheduleStatus.due

    (auto,) = db.rows(PolicyAutoDetails)
    assert auto.policy_id == policy.id and auto.vin == AUTO_DETAILS["vin"]
    assert auto.uninsured_motorist is True and auto.roadside_assistance is False

    (note,) = notices.sent
    assert note["customer_id"] == quote.customer_id
    assert notices.queued == [note["id"]]


async def test_customer_self_bind_keeps_the_quoting_agent() -> None:
    quoting_agent = uuid.uuid4()
    quote = make_quote(agent_id=quoting_agent)
    customer = make_user(UserRole.customer)
    policy = await policy_service.bind_quote(MemoryDB(quote), quote.id, customer)
    # A customer is never recorded as the policy's agent.
    assert policy.agent_id == quoting_agent


async def test_bind_home_policy_persists_home_details() -> None:
    quote = make_quote(PolicyType.home)
    db = MemoryDB(quote)
    policy = await policy_service.bind_quote(
        db, quote.id, make_user(UserRole.agent), payment_frequency=PaymentFrequency.annual
    )
    assert policy.policy_number.startswith("HOME-")
    (home,) = db.rows(PolicyHomeDetails)
    assert (home.city, home.flood_coverage) == ("Austin", True)
    assert home.earthquake_coverage is False
    (only,) = db.rows(PremiumSchedule)
    assert only.amount_due == Decimal("1200.00")


async def test_bind_life_policy_persists_beneficiaries() -> None:
    quote = make_quote(PolicyType.life)
    db = MemoryDB(quote)
    await policy_service.bind_quote(
        db, quote.id, make_user(UserRole.agent), payment_frequency=PaymentFrequency.quarterly
    )
    (life,) = db.rows(PolicyLifeDetails)
    assert life.coverage_amount == "500000" and life.policy_term_years == 20
    primary, contingent = sorted(db.rows(Beneficiary), key=lambda b: b.is_contingent)
    assert primary.full_name == "Sam Lee"
    assert primary.date_of_birth == date(1990, 4, 2)  # ISO string parsed
    assert primary.is_contingent is False
    assert contingent.is_contingent is True and contingent.date_of_birth is None
    assert len(db.rows(PremiumSchedule)) == 4


@pytest.mark.parametrize(
    ("kind", "details", "missing"),
    [
        (PolicyType.auto, {"make": "Honda"}, "vin"),
        (PolicyType.auto, {"vin": None}, "vin"),
        (PolicyType.life, {"coverage_amount": ""}, "coverage_amount"),
        (
            PolicyType.life,
            {"beneficiaries": [{"full_name": "Private"}, {"allocation_pct": None}]},
            "coverage_amount, full_name, allocation_pct",
        ),
    ],
)
async def test_missing_detail_fields_stop_binding_before_writes(
    kind: PolicyType, details: dict, missing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote = make_quote(kind, details=details)
    db = MemoryDB(quote)
    number = AsyncMock(return_value="unused")
    monkeypatch.setattr(policy_service, "next_policy_number", number)
    with pytest.raises(AppError) as exc:
        await policy_service.bind_quote(db, quote.id, make_user(UserRole.agent))
    assert exc.value.code == "QUOTE_DETAILS_INCOMPLETE"
    assert exc.value.status_code == 422
    assert exc.value.message == f"Missing quote details: {missing}."
    number.assert_not_called()
    assert db.added == []
    assert db.commits == 0
    assert quote.status == QuoteStatus.approved


async def test_quote_for_a_since_declined_customer_cannot_be_bound() -> None:
    """specs.md §6.3: declined is a hard decline, even after the quote was approved."""
    from app.models.enums import RiskTier
    from tests.test_quote_workflow import make_customer

    cust = make_customer(risk_tier=RiskTier.declined)
    quote = make_quote()
    quote.customer_id = cust.id
    db = MemoryDB(cust, quote)
    with pytest.raises(AppError) as exc:
        await policy_service.bind_quote(db, quote.id, make_user(UserRole.agent))
    assert exc.value.code == "CUSTOMER_DECLINED" and exc.value.status_code == 422
    assert quote.status == QuoteStatus.approved
    assert db.rows(Policy) == []


async def test_unrepresentable_existing_term() -> None:
    quote = make_quote(effective=date.max)
    db = MemoryDB(quote)
    with pytest.raises(AppError) as exc:
        await policy_service.bind_quote(db, quote.id, make_user(UserRole.agent))
    assert exc.value.status_code == 422
    assert not db.added and not db.commits
    assert quote.status == QuoteStatus.approved


def test_last_full_term() -> None:
    assert policy_service._expiration_date(date(9999, 1, 1)) == date.max
