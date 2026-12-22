"""Endorsements (mid-term changes, specs.md §6.4): request, approve, reject.

Approval moves money (it changes the policy's annual premium), so the $500
manager rule, the active-policy rule and the negative-premium guard are all
pinned here. Bugs are strict xfails.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.exceptions import AppError, ForbiddenError, NotFoundError
from app.models.audit import AuditLog
from app.models.billing import PremiumSchedule
from app.models.enums import (
    EndorsementStatus,
    EndorsementType,
    NotificationType,
    PaymentFrequency,
    PolicyStatus,
    PolicyType,
    PremiumScheduleStatus,
    UserRole,
)
from app.models.policy import Endorsement, Policy
from app.schemas.endorsement import EndorsementCreate
from app.services import endorsement_service, notification_service
from tests.memory_db import MemoryDB
from tests.test_claim_access import make_user


class Notices:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.queued: list[uuid.UUID] = []
        self.commits_at_queue: list[int] = []
        self.db: MemoryDB | None = None

    async def notify_customer(self, _db, customer_id, **kw):
        note = SimpleNamespace(id=uuid.uuid4())
        self.sent.append({"customer_id": customer_id, "id": note.id, **kw})
        return note

    def queue(self, nid: uuid.UUID) -> None:
        self.queued.append(nid)
        self.commits_at_queue.append(self.db.commits if self.db else -1)


@pytest.fixture(autouse=True)
def notices(monkeypatch: pytest.MonkeyPatch) -> Notices:
    box = Notices()
    monkeypatch.setattr(notification_service, "notify_customer", box.notify_customer)
    monkeypatch.setattr(notification_service, "queue_email", box.queue)
    return box


def make_policy(status: PolicyStatus = PolicyStatus.active) -> Policy:
    return Policy(
        id=uuid.uuid4(),
        policy_number="AUTO-2026-004201",
        customer_id=uuid.uuid4(),
        policy_type=PolicyType.auto,
        status=status,
        effective_date=date.today() - timedelta(days=60),
        expiration_date=date.today() + timedelta(days=305),
        annual_premium=Decimal("1200.00"),
        payment_frequency=PaymentFrequency.monthly,
    )


def make_endorsement(
    policy: Policy,
    *,
    impact: Decimal | None = Decimal("100.00"),
    status: EndorsementStatus = EndorsementStatus.pending,
    created_at: datetime | None = None,
) -> Endorsement:
    return Endorsement(
        id=uuid.uuid4(),
        policy_id=policy.id,
        endorsement_number=f"END-{policy.policy_number}-001",
        type=EndorsementType.coverage_change,
        effective_date=date.today(),
        description="Raise liability limit",
        premium_impact=impact,
        status=status,
        requested_by=uuid.uuid4(),
        created_at=created_at or datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


def request(impact: str = "100") -> EndorsementCreate:
    return EndorsementCreate(
        type=EndorsementType.coverage_change,
        effective_date=date.today() + timedelta(days=1),
        description="Add rental reimbursement",
        premium_impact=Decimal(impact),
    )


# --------------------------------------------------------------------------- #
# create                                                                       #
# --------------------------------------------------------------------------- #
async def test_request_on_unknown_policy_is_404() -> None:
    with pytest.raises(NotFoundError) as exc:
        await endorsement_service.create_endorsement(
            MemoryDB(), uuid.uuid4(), make_user(UserRole.agent), request()
        )
    assert exc.value.code == "POLICY_NOT_FOUND"


@pytest.mark.parametrize(
    "status",
    [PolicyStatus.lapsed, PolicyStatus.cancelled, PolicyStatus.expired, PolicyStatus.draft],
)
async def test_request_needs_an_active_policy(status: PolicyStatus) -> None:
    pol = make_policy(status)
    db = MemoryDB(pol)
    with pytest.raises(AppError) as exc:
        await endorsement_service.create_endorsement(
            db, pol.id, make_user(UserRole.agent), request()
        )
    assert exc.value.code == "POLICY_NOT_ACTIVE" and exc.value.status_code == 409
    assert db.added_of(Endorsement) == []


async def test_request_is_pending_numbered_and_attributed() -> None:
    pol = make_policy()
    agent = make_user(UserRole.agent)
    db = MemoryDB(pol)
    end = await endorsement_service.create_endorsement(db, pol.id, agent, request("75.50"))
    assert end.status == EndorsementStatus.pending
    assert end.requested_by == agent.id and end.approved_by is None
    assert end.premium_impact == Decimal("75.50")
    assert end.endorsement_number == "END-AUTO-2026-004201-001"
    assert db.commits == 1 and pol.annual_premium == Decimal("1200.00")


async def test_numbering_counts_only_this_policys_endorsements() -> None:
    pol, other = make_policy(), make_policy()
    db = MemoryDB(
        pol,
        other,
        make_endorsement(pol),
        make_endorsement(pol, status=EndorsementStatus.rejected),
        make_endorsement(other),
    )
    end = await endorsement_service.create_endorsement(
        db, pol.id, make_user(UserRole.agent), request()
    )
    assert end.endorsement_number == "END-AUTO-2026-004201-003"


async def test_to_read_serialises_a_new_request() -> None:
    pol = make_policy()
    end = await endorsement_service.create_endorsement(
        MemoryDB(pol), pol.id, make_user(UserRole.agent), request()
    )
    read = endorsement_service.to_read(end)
    assert read.id == end.id and read.status == EndorsementStatus.pending


# --------------------------------------------------------------------------- #
# list / get                                                                   #
# --------------------------------------------------------------------------- #
async def test_list_is_per_policy_newest_first() -> None:
    pol, other = make_policy(), make_policy()
    old = make_endorsement(pol, created_at=datetime(2026, 1, 1, tzinfo=UTC))
    new = make_endorsement(pol, created_at=datetime(2026, 6, 1, tzinfo=UTC))
    db = MemoryDB(pol, other, old, new, make_endorsement(other))
    assert await endorsement_service.list_endorsements(db, pol.id) == [new, old]


async def test_endorsement_must_belong_to_the_named_policy() -> None:
    pol, other = make_policy(), make_policy()
    end = make_endorsement(pol)
    db = MemoryDB(pol, other, end)
    assert await endorsement_service.get_endorsement(db, pol.id, end.id) is end
    with pytest.raises(NotFoundError) as exc:
        await endorsement_service.get_endorsement(db, other.id, end.id)
    assert exc.value.code == "ENDORSEMENT_NOT_FOUND"


# --------------------------------------------------------------------------- #
# approve                                                                      #
# --------------------------------------------------------------------------- #
async def test_agent_approves_a_small_increase(notices: Notices) -> None:
    pol = make_policy()
    end = make_endorsement(pol, impact=Decimal("120.00"))
    agent = make_user(UserRole.agent)
    db = MemoryDB(pol, end)
    notices.db = db
    await endorsement_service.approve_endorsement(db, pol.id, end.id, agent)
    assert end.status == EndorsementStatus.approved and end.approved_by == agent.id
    assert pol.annual_premium == Decimal("1320.00")
    [note] = notices.sent
    assert note["customer_id"] == pol.customer_id
    assert note["notification_type"] == NotificationType.endorsement_approved
    assert note["related_entity_id"] == end.id
    assert "$1,320.00" in note["body"] and pol.policy_number in note["body"]
    assert notices.queued == [note["id"]] and notices.commits_at_queue == [1]


async def test_agent_may_approve_exactly_500() -> None:
    pol = make_policy()
    end = make_endorsement(pol, impact=Decimal("500.00"))
    await endorsement_service.approve_endorsement(
        MemoryDB(pol, end), pol.id, end.id, make_user(UserRole.agent)
    )
    assert pol.annual_premium == Decimal("1700.00")


async def test_increase_over_500_needs_a_manager(notices: Notices) -> None:
    pol = make_policy()
    end = make_endorsement(pol, impact=Decimal("500.01"))
    db = MemoryDB(pol, end)
    with pytest.raises(ForbiddenError):
        await endorsement_service.approve_endorsement(
            db, pol.id, end.id, make_user(UserRole.agent)
        )
    assert end.status == EndorsementStatus.pending and end.approved_by is None
    assert pol.annual_premium == Decimal("1200.00") and db.commits == 0
    assert notices.sent == []


@pytest.mark.parametrize("role", [UserRole.manager, UserRole.super_admin])
async def test_manager_or_admin_approves_a_large_increase(role: UserRole) -> None:
    pol = make_policy()
    end = make_endorsement(pol, impact=Decimal("900"))
    await endorsement_service.approve_endorsement(
        MemoryDB(pol, end), pol.id, end.id, make_user(role)
    )
    assert pol.annual_premium == Decimal("2100.00")


async def test_agent_may_approve_any_decrease() -> None:
    pol = make_policy()
    end = make_endorsement(pol, impact=Decimal("-800"))
    await endorsement_service.approve_endorsement(
        MemoryDB(pol, end), pol.id, end.id, make_user(UserRole.agent)
    )
    assert pol.annual_premium == Decimal("400.00")


async def test_missing_impact_is_treated_as_zero() -> None:
    pol = make_policy()
    end = make_endorsement(pol, impact=None)
    await endorsement_service.approve_endorsement(
        MemoryDB(pol, end), pol.id, end.id, make_user(UserRole.agent)
    )
    assert end.status == EndorsementStatus.approved
    assert pol.annual_premium == Decimal("1200.00")


async def test_decrease_below_zero_premium_is_refused() -> None:
    pol = make_policy()
    end = make_endorsement(pol, impact=Decimal("-1200.01"))
    db = MemoryDB(pol, end)
    with pytest.raises(AppError) as exc:
        await endorsement_service.approve_endorsement(
            db, pol.id, end.id, make_user(UserRole.manager)
        )
    assert exc.value.code == "INVALID_PREMIUM_IMPACT" and exc.value.status_code == 422
    assert end.status == EndorsementStatus.pending
    assert pol.annual_premium == Decimal("1200.00")


async def test_decrease_to_exactly_zero_is_allowed() -> None:
    pol = make_policy()
    end = make_endorsement(pol, impact=Decimal("-1200.00"))
    await endorsement_service.approve_endorsement(
        MemoryDB(pol, end), pol.id, end.id, make_user(UserRole.manager)
    )
    assert pol.annual_premium == Decimal("0.00")


@pytest.mark.parametrize("status", [EndorsementStatus.approved, EndorsementStatus.rejected])
async def test_only_pending_endorsements_can_be_approved(status: EndorsementStatus) -> None:
    pol = make_policy()
    end = make_endorsement(pol, status=status)
    with pytest.raises(AppError) as exc:
        await endorsement_service.approve_endorsement(
            MemoryDB(pol, end), pol.id, end.id, make_user(UserRole.manager)
        )
    assert exc.value.code == "INVALID_ENDORSEMENT_STATUS"
    assert pol.annual_premium == Decimal("1200.00")


async def test_approval_after_the_policy_lapsed_is_refused() -> None:
    pol = make_policy()
    end = make_endorsement(pol)
    pol.status = PolicyStatus.lapsed
    with pytest.raises(AppError) as exc:
        await endorsement_service.approve_endorsement(
            MemoryDB(pol, end), pol.id, end.id, make_user(UserRole.manager)
        )
    assert exc.value.code == "POLICY_NOT_ACTIVE"
    assert end.status == EndorsementStatus.pending


async def test_approval_when_policy_row_is_gone_is_404() -> None:
    pol = make_policy()
    end = make_endorsement(pol)
    with pytest.raises(NotFoundError) as exc:
        await endorsement_service.approve_endorsement(
            MemoryDB(end), pol.id, end.id, make_user(UserRole.manager)
        )
    assert exc.value.code == "POLICY_NOT_FOUND"


# --------------------------------------------------------------------------- #
# reject                                                                       #
# --------------------------------------------------------------------------- #
async def test_reject_appends_reason_and_records_decider() -> None:
    pol = make_policy()
    end = make_endorsement(pol)
    manager = make_user(UserRole.manager)
    db = MemoryDB(pol, end)
    await endorsement_service.reject_endorsement(db, pol.id, end.id, manager, "Not covered")
    assert end.status == EndorsementStatus.rejected and end.approved_by == manager.id
    assert end.description == "Raise liability limit\n[Rejected] Not covered"
    assert pol.annual_premium == Decimal("1200.00") and db.commits == 1


async def test_reject_without_reason_or_description() -> None:
    pol = make_policy()
    end = make_endorsement(pol)
    end.description = None
    await endorsement_service.reject_endorsement(
        MemoryDB(pol, end), pol.id, end.id, make_user(UserRole.manager)
    )
    assert end.status == EndorsementStatus.rejected and end.description is None


async def test_reason_on_empty_description_has_no_leading_newline() -> None:
    pol = make_policy()
    end = make_endorsement(pol)
    end.description = None
    await endorsement_service.reject_endorsement(
        MemoryDB(pol, end), pol.id, end.id, make_user(UserRole.manager), "dup"
    )
    assert end.description == "[Rejected] dup"


async def test_decided_endorsement_cannot_be_rejected() -> None:
    pol = make_policy()
    end = make_endorsement(pol, status=EndorsementStatus.approved)
    with pytest.raises(AppError) as exc:
        await endorsement_service.reject_endorsement(
            MemoryDB(pol, end), pol.id, end.id, make_user(UserRole.manager), "late"
        )
    assert exc.value.code == "INVALID_ENDORSEMENT_STATUS"
    assert end.status == EndorsementStatus.approved


# --------------------------------------------------------------------------- #
# Bugs (strict xfail)                                                          #
# --------------------------------------------------------------------------- #
async def test_generated_endorsement_number_fits_its_column() -> None:
    pol = make_policy()
    end = await endorsement_service.create_endorsement(
        MemoryDB(pol), pol.id, make_user(UserRole.agent), request()
    )
    limit = Endorsement.__table__.c.endorsement_number.type.length
    assert end.endorsement_number is not None
    assert len(end.endorsement_number) <= limit, (end.endorsement_number, limit)
    # The longest possible number (a policy_number at its 30-char limit) must fit too.
    assert len("END-") + 30 + len("-999") <= limit


async def test_endorsement_approval_is_audited() -> None:
    pol = make_policy()
    end = make_endorsement(pol, impact=Decimal("50"))
    db = MemoryDB(pol, end)
    agent = make_user(UserRole.agent)
    await endorsement_service.approve_endorsement(db, pol.id, end.id, agent)
    [approval, change] = db.added_of(AuditLog)
    assert approval.action == "endorsement.approved"
    assert change.entity_type == "policy" and change.entity_id == pol.id
    assert change.actor_id == agent.id and change.actor_role == agent.role
    assert change.old_value == {"annual_premium": "1200.00"}
    assert change.new_value == {"annual_premium": "1250.00"}


async def test_zero_impact_only_audits_endorsement():
    pol = make_policy()
    end = make_endorsement(pol, impact=Decimal("0"))
    db = MemoryDB(pol, end)
    await endorsement_service.approve_endorsement(
        db, pol.id, end.id, make_user(UserRole.agent)
    )
    assert [a.action for a in db.added_of(AuditLog)] == ["endorsement.approved"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "BUG (money): approve_endorsement changes policy.annual_premium but leaves the "
        "premium schedule untouched, so the customer keeps being billed the old "
        "installments and the schedule no longer sums to the premium. specs.md §6.4 "
        "asks for a pro-rated premium impact."
    ),
)
async def test_approved_increase_reaches_the_unpaid_installments() -> None:
    pol = make_policy()
    schedules = [
        PremiumSchedule(
            id=uuid.uuid4(),
            policy_id=pol.id,
            due_date=date.today() + timedelta(days=30 * n),
            amount_due=Decimal("100.00"),
            status=PremiumScheduleStatus.upcoming,
        )
        for n in range(1, 11)
    ]
    end = make_endorsement(pol, impact=Decimal("240.00"))
    db = MemoryDB(pol, end, *schedules)
    await endorsement_service.approve_endorsement(
        db, pol.id, end.id, make_user(UserRole.agent)
    )
    assert sum(s.amount_due for s in schedules) > Decimal("1000.00")


async def test_request_and_rejection_are_audited_with_the_premium_change() -> None:
    pol = make_policy()
    agent = make_user(UserRole.agent)
    manager = make_user(UserRole.manager)
    db = MemoryDB(pol)
    end = await endorsement_service.create_endorsement(db, pol.id, agent, request("75.50"))
    await endorsement_service.reject_endorsement(db, pol.id, end.id, manager, "Not covered")
    rows = db.added_of(AuditLog)
    assert [a.action for a in rows] == ["endorsement.requested", "endorsement.rejected"]
    assert all(a.entity_id == end.id for a in rows)
    assert rows[0].actor_id == agent.id
    assert rows[0].new_value["premium_impact"] == "75.50"
    assert rows[1].actor_id == manager.id
    assert rows[1].new_value == {"status": "rejected", "reason": "Not covered"}


async def test_approval_audit_records_old_and_new_premium() -> None:
    pol = make_policy()
    end = make_endorsement(pol, impact=Decimal("50"))
    db = MemoryDB(pol, end)
    await endorsement_service.approve_endorsement(
        db, pol.id, end.id, make_user(UserRole.agent)
    )
    [row] = [e for e in db.added_of(AuditLog) if e.entity_type == "endorsement"]
    assert row.old_value == {"status": "pending", "annual_premium": "1200.00"}
    assert row.new_value["annual_premium"] == "1250.00"


async def test_refused_approval_writes_no_audit_row() -> None:
    pol = make_policy()
    end = make_endorsement(pol, impact=Decimal("900"))
    db = MemoryDB(pol, end)
    with pytest.raises(ForbiddenError):
        await endorsement_service.approve_endorsement(
            db, pol.id, end.id, make_user(UserRole.agent)
        )
    assert db.added_of(AuditLog) == []
