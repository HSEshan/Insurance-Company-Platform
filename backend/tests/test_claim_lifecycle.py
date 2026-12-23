"""Claim submission guards, decision rules and money movements.

Covers the paths the access tests do not: who may file a claim and on which
policy, the ``$10,000`` manager-approval threshold (specs.md §4), the state
machine's refusals, dispute resolution and the payout record ``pay_claim``
writes.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.core.exceptions import AppError, ForbiddenError, NotFoundError
from app.models.audit import AuditLog
from app.models.billing import Payment
from app.models.claim import ClaimNote
from app.models.customer import Customer
from app.models.enums import (
    ClaimNoteType,
    ClaimStatus,
    ClaimType,
    PaymentStatus,
    PaymentType,
    PolicyStatus,
    PolicyType,
    UserRole,
)
from app.models.notification import Notification
from app.models.policy import Policy
from app.schemas.claim import (
    ClaimApprove,
    ClaimCreate,
    ClaimNoteCreate,
    ClaimReject,
    ClaimResolveDispute,
)
from app.services import claim_service, notification_service
from app.workers import tasks as worker_tasks
from tests.memory_db import MemoryDB
from tests.test_claim_access import FakeSession, make_claim, make_user


@pytest.fixture(autouse=True)
def _quiet_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_notification(*_a, **_k):
        return None

    async def _claim_number(_db) -> str:
        return "CLM-2026-000042"

    monkeypatch.setattr(worker_tasks, "enqueue", lambda *a, **k: None)
    monkeypatch.setattr(notification_service, "notify_customer", _no_notification)
    monkeypatch.setattr(claim_service, "next_claim_number", _claim_number)


def make_policy(
    *,
    customer_id: uuid.UUID | None = None,
    policy_type: PolicyType = PolicyType.auto,
    status: PolicyStatus = PolicyStatus.active,
    effective: date | None = None,
) -> Policy:
    return Policy(
        id=uuid.uuid4(),
        policy_number="POL-2026-000001",
        customer_id=customer_id or uuid.uuid4(),
        policy_type=policy_type,
        status=status,
        effective_date=effective or date.today() - timedelta(days=200),
        expiration_date=date.today() + timedelta(days=165),
    )


def claim_payload(policy: Policy, **overrides) -> ClaimCreate:
    fields = {
        "policy_id": policy.id,
        "claim_type": ClaimType.auto_collision,
        "incident_date": date.today() - timedelta(days=2),
        "description": "Rear-ended at a red light on Main St.",
        "estimated_damage": Decimal("1200"),
    }
    fields.update(overrides)
    return ClaimCreate(**fields)


def customer_for(user, policy: Policy) -> Customer:
    return Customer(id=policy.customer_id, user_id=user.id)


# --------------------------------------------------------------------------- #
# submit_claim                                                                 #
# --------------------------------------------------------------------------- #
async def test_submit_on_unknown_policy_is_404() -> None:
    policy = make_policy()
    with pytest.raises(NotFoundError) as exc:
        await claim_service.submit_claim(
            FakeSession(None), make_user(UserRole.super_admin), claim_payload(policy)
        )
    assert exc.value.code == "POLICY_NOT_FOUND"


@pytest.mark.parametrize(
    "status", [s for s in PolicyStatus if s != PolicyStatus.active]
)
async def test_claims_only_on_active_policies(status: PolicyStatus) -> None:
    policy = make_policy(status=status)
    with pytest.raises(AppError) as exc:
        await claim_service.submit_claim(
            FakeSession(policy), make_user(UserRole.super_admin), claim_payload(policy)
        )
    assert exc.value.code == "POLICY_NOT_ACTIVE"
    assert exc.value.status_code == 409


async def test_customer_cannot_file_on_someone_elses_policy() -> None:
    me = make_user(UserRole.customer)
    policy = make_policy()
    my_profile = Customer(id=uuid.uuid4(), user_id=me.id)
    db = FakeSession(policy, my_profile)
    with pytest.raises(ForbiddenError):
        await claim_service.submit_claim(db, me, claim_payload(policy))
    assert db.commits == 0


async def test_customer_without_profile_cannot_file() -> None:
    me = make_user(UserRole.customer)
    policy = make_policy()
    with pytest.raises(ForbiddenError):
        await claim_service.submit_claim(FakeSession(policy, None), me, claim_payload(policy))


@pytest.mark.parametrize("role", [UserRole.adjuster, UserRole.manager])
async def test_adjusters_and_managers_cannot_file_claims(role: UserRole) -> None:
    policy = make_policy()
    with pytest.raises(ForbiddenError):
        await claim_service.submit_claim(
            FakeSession(policy), make_user(role), claim_payload(policy)
        )


@pytest.mark.parametrize(
    ("policy_type", "claim_type"),
    [
        (PolicyType.auto, ClaimType.home_dwelling),
        (PolicyType.home, ClaimType.auto_collision),
        (PolicyType.life, ClaimType.auto_liability),
        (PolicyType.auto, ClaimType.life_death_benefit),
    ],
)
async def test_claim_type_must_match_policy_type(
    policy_type: PolicyType, claim_type: ClaimType
) -> None:
    policy = make_policy(policy_type=policy_type)
    with pytest.raises(AppError) as exc:
        await claim_service.submit_claim(
            FakeSession(policy),
            make_user(UserRole.super_admin),
            claim_payload(policy, claim_type=claim_type),
        )
    assert exc.value.code == "INVALID_CLAIM_TYPE"


async def test_incident_in_the_future_is_rejected() -> None:
    policy = make_policy()
    with pytest.raises(AppError) as exc:
        await claim_service.submit_claim(
            FakeSession(policy),
            make_user(UserRole.super_admin),
            claim_payload(policy, incident_date=date.today() + timedelta(days=1)),
        )
    assert exc.value.code == "INVALID_INCIDENT_DATE"


async def test_incident_before_coverage_is_rejected() -> None:
    policy = make_policy(effective=date.today() - timedelta(days=10))
    with pytest.raises(AppError) as exc:
        await claim_service.submit_claim(
            FakeSession(policy),
            make_user(UserRole.super_admin),
            claim_payload(policy, incident_date=date.today() - timedelta(days=11)),
        )
    assert exc.value.code == "INCIDENT_BEFORE_COVERAGE"


async def test_customer_files_on_own_policy_and_claim_is_bound_to_policy_owner() -> None:
    me = make_user(UserRole.customer)
    policy = make_policy()
    # policy, own profile, prior-claims count
    db = FakeSession(policy, customer_for(me, policy), 0)

    async def flush() -> None:  # like the real session: ids exist from here on
        for row in db.added:
            row.id = row.id or uuid.uuid4()

    db.flush = flush

    claim = await claim_service.submit_claim(
        db, me, claim_payload(policy, estimated_damage=Decimal("1200.005"))
    )

    assert claim.status == ClaimStatus.submitted
    assert claim.customer_id == policy.customer_id
    assert claim.policy_id == policy.id
    assert claim.adjuster_id is None
    assert claim.reported_date == date.today()
    # Stored at the column's precision so the worker re-score agrees.
    assert claim.estimated_damage == Decimal("1200.01")
    assert db.commits == 1
    [event] = [row for row in db.added if isinstance(row, AuditLog)]
    assert event.action == "claim.submitted"
    assert (event.entity_id, event.actor_id) == (claim.id, me.id)
    assert event.old_value is None
    assert event.new_value == {
        "status": "submitted",
        "claim_number": claim.claim_number,
        "claim_type": claim.claim_type.value,
    }


@pytest.mark.parametrize("role", [UserRole.customer, UserRole.agent])
async def test_risky_submission_is_flagged_with_an_internal_note(role) -> None:
    policy = make_policy(effective=date.today() - timedelta(days=5))
    filer = make_user(role)
    profiles = [customer_for(filer, policy)] if role == UserRole.customer else []
    db = FakeSession(policy, *profiles, 3)

    async def flush():
        for row in db.added:
            row.id = row.id or uuid.uuid4()

    db.flush = flush
    claim = await claim_service.submit_claim(
        db,
        filer,
        claim_payload(
            policy,
            incident_date=date.today() - timedelta(days=1),
            estimated_damage=Decimal("75000"),
        ),
    )
    assert_note_event(db, None)
    assert claim.fraud_flag is True
    notes = [o for o in db.added if isinstance(o, ClaimNote)]
    assert len(notes) == 1
    assert notes[0].is_visible_to_customer is False
    assert notes[0].note_type == ClaimNoteType.system
    assert notes[0].body.startswith(claim_service.FRAUD_NOTE_PREFIX)


# --------------------------------------------------------------------------- #
# approve / reject                                                             #
# --------------------------------------------------------------------------- #
def _actions(db: FakeSession) -> list[str]:
    return [getattr(o, "action", "") for o in db.added if hasattr(o, "action")]


async def test_adjuster_cannot_approve_above_the_large_claim_threshold() -> None:
    adjuster = make_user(UserRole.adjuster)
    claim = make_claim(status=ClaimStatus.investigating, adjuster_id=adjuster.id)
    db = FakeSession(claim)
    with pytest.raises(ForbiddenError):
        await claim_service.approve_claim(
            db, claim.id, adjuster, ClaimApprove(approved_amount=Decimal("10000.01"))
        )
    assert claim.status == ClaimStatus.investigating
    assert claim.approved_amount is None
    assert db.commits == 0


async def test_adjuster_can_approve_exactly_the_threshold() -> None:
    adjuster = make_user(UserRole.adjuster)
    claim = make_claim(status=ClaimStatus.investigating, adjuster_id=adjuster.id)
    db = FakeSession(claim)
    await claim_service.approve_claim(
        db, claim.id, adjuster, ClaimApprove(approved_amount=Decimal("10000"))
    )
    assert claim.status == ClaimStatus.approved
    assert claim.approved_amount == Decimal("10000")
    assert "claim.approved" in _actions(db)


async def test_manager_can_approve_a_large_claim_and_it_is_audited() -> None:
    manager = make_user(UserRole.manager)
    claim = make_claim(status=ClaimStatus.assigned, adjuster_id=uuid.uuid4())
    db = FakeSession(claim)
    await claim_service.approve_claim(
        db, claim.id, manager, ClaimApprove(approved_amount=Decimal("250000"))
    )
    assert claim.status == ClaimStatus.approved
    audit = next(o for o in db.added if getattr(o, "action", None) == "claim.approved")
    assert audit.actor_id == manager.id
    assert audit.old_value == {"status": "assigned"}
    assert audit.new_value["approved_amount"] == "250000"


@pytest.mark.parametrize(
    "status",
    [
        ClaimStatus.submitted,
        ClaimStatus.approved,
        ClaimStatus.rejected,
        ClaimStatus.disputed,
        ClaimStatus.paid,
        ClaimStatus.closed,
    ],
)
async def test_cannot_decide_a_claim_outside_review(status: ClaimStatus) -> None:
    manager = make_user(UserRole.manager)
    claim = make_claim(status=status, adjuster_id=uuid.uuid4())
    with pytest.raises(AppError) as exc:
        await claim_service.approve_claim(
            FakeSession(claim), claim.id, manager, ClaimApprove(approved_amount=Decimal("1"))
        )
    assert exc.value.code == "INVALID_CLAIM_STATUS"
    with pytest.raises(AppError) as exc:
        await claim_service.reject_claim(
            FakeSession(claim), claim.id, manager, ClaimReject(reason="no")
        )
    assert exc.value.code == "INVALID_CLAIM_STATUS"
    assert claim.status == status


async def test_agent_can_see_but_not_decide_a_claim() -> None:
    agent = make_user(UserRole.agent)
    claim = make_claim(status=ClaimStatus.investigating, adjuster_id=uuid.uuid4())
    with pytest.raises(ForbiddenError):
        await claim_service.approve_claim(
            FakeSession(claim), claim.id, agent, ClaimApprove(approved_amount=Decimal("5"))
        )
    with pytest.raises(ForbiddenError):
        await claim_service.reject_claim(
            FakeSession(claim), claim.id, agent, ClaimReject(reason="no")
        )
    assert claim.status == ClaimStatus.investigating


async def test_rejection_leaves_customer_visible_reason_and_audit() -> None:
    adjuster = make_user(UserRole.adjuster)
    claim = make_claim(status=ClaimStatus.investigating, adjuster_id=adjuster.id)
    db = FakeSession(claim)
    await claim_service.reject_claim(
        db, claim.id, adjuster, ClaimReject(reason="Pre-existing damage")
    )
    assert claim.status == ClaimStatus.rejected
    note = next(o for o in db.added if isinstance(o, ClaimNote))
    assert note.is_visible_to_customer is True
    assert "Pre-existing damage" in note.body
    assert "claim.rejected" in _actions(db)
    assert_note_event(db, adjuster)
    rejection = next(o for o in db.added if getattr(o, "action", "") == "claim.rejected")
    assert rejection.new_value == {"status": "rejected", "reason": "Pre-existing damage"}


# --------------------------------------------------------------------------- #
# dispute / resolve                                                            #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status", [s for s in ClaimStatus if s != ClaimStatus.rejected])
async def test_only_rejected_claims_can_be_disputed(status: ClaimStatus) -> None:
    admin = make_user(UserRole.super_admin)
    claim = make_claim(status=status)
    with pytest.raises(AppError) as exc:
        await claim_service.dispute_claim(FakeSession(claim), claim.id, admin, "unfair")
    assert exc.value.code == "INVALID_CLAIM_STATUS"


async def test_customer_disputes_own_rejected_claim() -> None:
    me = make_user(UserRole.customer)
    claim = make_claim(status=ClaimStatus.rejected)
    db = FakeSession(claim, Customer(id=claim.customer_id, user_id=me.id))
    await claim_service.dispute_claim(db, claim.id, me, "The damage is new.")
    assert claim.status == ClaimStatus.disputed
    assert_note_event(db, me)
    assert_transition(db, claim, me, ClaimStatus.rejected, ClaimStatus.disputed)


def assert_note_event(db, actor):
    [note] = [o for o in db.added if isinstance(o, ClaimNote)]
    [event] = [
        o for o in db.added if isinstance(o, AuditLog) and o.entity_type == "claim_note"
    ]
    assert event.entity_id == note.id and note.id is not None
    assert (event.actor_id, event.actor_role) == (
        (actor.id, actor.role) if actor else (None, None)
    )
    assert event.new_value == {
        "claim_id": str(note.claim_id),
        "note_type": note.note_type.value,
        "is_visible_to_customer": note.is_visible_to_customer,
    }


def assert_transition(db, claim, actor, before, after):
    assert db.commits == 1
    assert claim.status == after
    events = [o for o in db.added if isinstance(o, AuditLog) and o.entity_type == "claim"]
    assert len(events) == 1
    event = events[0]
    assert (event.entity_type, event.entity_id) == ("claim", claim.id)
    assert (event.actor_id, event.actor_role) == (actor.id, actor.role)
    assert event.action == f"claim.{after.value}"
    assert event.old_value == {"status": before.value}
    assert event.new_value == {"status": after.value}


async def test_failed_close_leaves_audit_empty():
    claim = make_claim(status=ClaimStatus.assigned)
    db = FakeSession(claim)
    with pytest.raises(AppError):
        await claim_service.close_claim(db, claim.id, make_user(UserRole.manager))
    assert db.commits == 0
    assert not db.added


@pytest.mark.parametrize("before", [ClaimStatus.paid, ClaimStatus.rejected])
async def test_close_audits_previous_status(before):
    claim = make_claim(status=before)
    manager = make_user(UserRole.manager)
    db = FakeSession(claim)
    await claim_service.close_claim(db, claim.id, manager)
    assert_transition(db, claim, manager, before, ClaimStatus.closed)


@pytest.mark.parametrize("before", [ClaimStatus.assigned, ClaimStatus.investigating])
async def test_request_info_audits_status_without_message(before):
    actor = make_user(UserRole.adjuster)
    claim = make_claim(status=before, adjuster_id=actor.id)
    db = FakeSession(claim)
    await claim_service.request_info(db, claim.id, actor, "Provide the estimate.")
    assert_note_event(db, actor)
    assert_transition(db, claim, actor, before, ClaimStatus.info_requested)


@pytest.mark.parametrize("path", ["start", "resume", "note"])
async def test_investigation_audits_each_entry_path(path):
    actor = make_user(UserRole.adjuster)
    before = ClaimStatus.info_requested if path == "resume" else ClaimStatus.assigned
    claim = make_claim(status=before, adjuster_id=actor.id)
    db = FakeSession(claim)
    if path == "note":
        note = ClaimNoteCreate(body="Inspection", note_type=ClaimNoteType.investigation)
        await claim_service.add_note(db, claim.id, actor, note)
        assert_note_event(db, actor)
    else:
        await claim_service.start_investigation(db, claim.id, actor)
    assert_transition(db, claim, actor, before, ClaimStatus.investigating)


@pytest.mark.parametrize("role", [UserRole.agent, UserRole.manager])
async def test_staff_cannot_file_a_dispute_for_the_customer(role: UserRole) -> None:
    claim = make_claim(status=ClaimStatus.rejected)
    with pytest.raises(ForbiddenError):
        await claim_service.dispute_claim(FakeSession(claim), claim.id, make_user(role), "x")
    assert claim.status == ClaimStatus.rejected


@pytest.mark.xfail(
    strict=True,
    reason="BUG: specs.md §6.5 'Customer disputes within 30 days of rejection' is "
    "not enforced; dispute_claim accepts a rejection of any age.",
)
async def test_dispute_after_the_30_day_window_is_refused() -> None:
    me = make_user(UserRole.customer)
    claim = make_claim(status=ClaimStatus.rejected)
    claim.updated_at = datetime.now(UTC) - timedelta(days=90)
    db = FakeSession(claim, Customer(id=claim.customer_id, user_id=me.id))
    with pytest.raises(AppError):
        await claim_service.dispute_claim(db, claim.id, me, "Late dispute.")


async def test_overturning_a_dispute_requires_an_amount() -> None:
    manager = make_user(UserRole.manager)
    claim = make_claim(status=ClaimStatus.disputed)
    with pytest.raises(AppError) as exc:
        await claim_service.resolve_dispute(
            FakeSession(claim),
            claim.id,
            manager,
            ClaimResolveDispute(uphold_rejection=False),
        )
    assert exc.value.code == "AMOUNT_REQUIRED"
    assert claim.status == ClaimStatus.disputed


async def test_overturning_a_dispute_approves_the_given_amount() -> None:
    manager = make_user(UserRole.manager)
    claim = make_claim(status=ClaimStatus.disputed)
    await claim_service.resolve_dispute(
        FakeSession(claim),
        claim.id,
        manager,
        ClaimResolveDispute(uphold_rejection=False, approved_amount=Decimal("4200")),
    )
    assert claim.status == ClaimStatus.approved
    assert claim.approved_amount == Decimal("4200")


@pytest.mark.parametrize("status", [s for s in ClaimStatus if s != ClaimStatus.disputed])
async def test_only_disputed_claims_can_be_resolved(status: ClaimStatus) -> None:
    claim = make_claim(status=status)
    with pytest.raises(AppError) as exc:
        await claim_service.resolve_dispute(
            FakeSession(claim),
            claim.id,
            make_user(UserRole.manager),
            ClaimResolveDispute(uphold_rejection=True),
        )
    assert exc.value.code == "INVALID_CLAIM_STATUS"


@pytest.mark.parametrize("uphold", [True, False])
async def test_dispute_resolution_is_audited(uphold: bool) -> None:
    """specs.md §6.5: 'All dispute decisions logged in audit trail'."""
    claim = make_claim(status=ClaimStatus.disputed)
    manager = make_user(UserRole.manager)
    db = FakeSession(claim)
    await claim_service.resolve_dispute(
        db,
        claim.id,
        manager,
        ClaimResolveDispute(
            uphold_rejection=uphold, approved_amount=None if uphold else Decimal("900")
        ),
    )
    assert_note_event(db, manager)
    audit = next(o for o in db.added if getattr(o, "action", None) == "claim.dispute_resolved")
    assert audit.actor_id == manager.id
    assert audit.entity_id == claim.id
    assert audit.old_value == {"status": "disputed"}
    if uphold:
        assert audit.new_value == {"status": "rejected", "outcome": "upheld"}
    else:
        assert audit.new_value == {
            "status": "approved", "outcome": "overturned", "approved_amount": "900"
        }


async def test_refused_dispute_resolution_writes_no_audit_row() -> None:
    claim = make_claim(status=ClaimStatus.disputed)
    db = FakeSession(claim)
    with pytest.raises(AppError):
        await claim_service.resolve_dispute(
            db, claim.id, make_user(UserRole.manager),
            ClaimResolveDispute(uphold_rejection=False),
        )
    assert "claim.dispute_resolved" not in _actions(db)


# --------------------------------------------------------------------------- #
# pay / close                                                                  #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status", [s for s in ClaimStatus if s != ClaimStatus.approved])
async def test_only_approved_claims_can_be_paid(status: ClaimStatus) -> None:
    claim = make_claim(status=status)
    claim.approved_amount = Decimal("100")
    db = FakeSession(claim)
    with pytest.raises(AppError) as exc:
        await claim_service.pay_claim(db, claim.id, make_user(UserRole.manager))
    assert exc.value.code == "INVALID_CLAIM_STATUS"
    assert not any(isinstance(o, Payment) for o in db.added)


async def test_approved_claim_without_amount_is_not_paid() -> None:
    claim = make_claim(status=ClaimStatus.approved)
    db = FakeSession(claim)
    with pytest.raises(AppError) as exc:
        await claim_service.pay_claim(db, claim.id, make_user(UserRole.manager))
    assert exc.value.code == "AMOUNT_REQUIRED"
    assert claim.status == ClaimStatus.approved
    assert not any(isinstance(o, Payment) for o in db.added)


async def test_payout_records_exactly_the_approved_amount() -> None:
    manager = make_user(UserRole.manager)
    claim = make_claim(status=ClaimStatus.approved)
    claim.approved_amount = Decimal("3150.75")
    db = FakeSession(claim)

    await claim_service.pay_claim(db, claim.id, manager)

    assert claim.status == ClaimStatus.paid
    assert claim.final_payout == Decimal("3150.75")
    payments = [o for o in db.added if isinstance(o, Payment)]
    assert len(payments) == 1
    payout = payments[0]
    [event] = [o for o in db.added if isinstance(o, AuditLog) and o.entity_type == "payment"]
    assert event.entity_id == payout.id and payout.id is not None
    assert event.new_value["amount"] == "3150.75"
    assert event.actor_id == manager.id and event.actor_role == manager.role
    assert payout.payment_type == PaymentType.claim_payout
    assert payout.amount == Decimal("3150.75")
    assert payout.status == PaymentStatus.completed
    assert payout.customer_id == claim.customer_id
    assert payout.claim_id == claim.id
    assert payout.created_by == manager.id
    assert db.commits == 1


async def test_payout_writes_a_claim_paid_audit_row() -> None:
    """specs.md §6.9: every write on claims and payments is audited (§6.8 names
    the event ``claim.paid``)."""
    manager = make_user(UserRole.manager)
    claim = make_claim(status=ClaimStatus.approved)
    claim.approved_amount = Decimal("3150.75")
    db = FakeSession(claim)

    await claim_service.pay_claim(db, claim.id, manager)

    rows = [o for o in db.added if getattr(o, "action", None) == "claim.paid"]
    assert len(rows) == 1
    audit = rows[0]
    assert audit.actor_id == manager.id
    assert_note_event(db, manager)
    assert audit.entity_type == "claim" and audit.entity_id == claim.id
    assert audit.old_value == {"status": "approved"}
    assert audit.new_value == {
        "status": "paid",
        "final_payout": "3150.75",
        "reference_number": f"PAY-{claim.claim_number}",
    }


@pytest.mark.parametrize("approved_amount", [None, Decimal("10")])
async def test_refused_payout_writes_no_audit_row(approved_amount: Decimal | None) -> None:
    # None: approved but no amount; Decimal: wrong status (already paid).
    status = ClaimStatus.approved if approved_amount is None else ClaimStatus.paid
    claim = make_claim(status=status)
    claim.approved_amount = approved_amount
    db = FakeSession(claim)
    with pytest.raises(AppError):
        await claim_service.pay_claim(db, claim.id, make_user(UserRole.manager))
    assert "claim.paid" not in _actions(db)


async def test_a_paid_claim_cannot_be_paid_twice() -> None:
    manager = make_user(UserRole.manager)
    claim = make_claim(status=ClaimStatus.approved)
    claim.approved_amount = Decimal("10")
    await claim_service.pay_claim(FakeSession(claim), claim.id, manager)
    db = FakeSession(claim)
    with pytest.raises(AppError):
        await claim_service.pay_claim(db, claim.id, manager)
    assert not any(isinstance(o, Payment) for o in db.added)


@pytest.mark.parametrize(
    "status", [s for s in ClaimStatus if s not in {ClaimStatus.paid, ClaimStatus.rejected}]
)
async def test_only_paid_or_rejected_claims_close(status: ClaimStatus) -> None:
    claim = make_claim(status=status)
    with pytest.raises(AppError) as exc:
        await claim_service.close_claim(
            FakeSession(claim), claim.id, make_user(UserRole.manager)
        )
    assert exc.value.code == "INVALID_CLAIM_STATUS"


@pytest.mark.parametrize("active", [True, False])
async def test_dispute_notifies_active_staff_once(active: bool) -> None:
    manager = make_user(UserRole.manager)
    inactive = make_user(UserRole.manager)
    inactive.is_active = False
    adjuster = make_user(UserRole.adjuster)
    adjuster.is_active = active
    claim = make_claim(status=ClaimStatus.rejected, adjuster_id=adjuster.id)
    db = MemoryDB(claim, inactive, manager, adjuster)
    await claim_service.dispute_claim(db, claim.id, make_user(UserRole.super_admin), "x")
    recipients = [n.user_id for n in db.added_of(Notification)]
    assert recipients.count(manager.id) == 1
    assert recipients.count(adjuster.id) == int(active)
    assert inactive.id not in recipients
