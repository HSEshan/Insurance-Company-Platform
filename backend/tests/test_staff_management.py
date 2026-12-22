"""Super Admin staff management: creation, role changes, deactivation, resets.

specs.md §6.11 makes this the internal trust boundary: only a Super Admin may
create or change staff, nobody may change their own role, the last active
Super Admin can never be demoted or deactivated, an agent's book or an
adjuster's queue must be handed to someone eligible before they leave the
role, and every create / role change / deactivation is audited. These tests run
the real service against ``MemoryDB`` so the reassignment ``UPDATE`` statements
are checked against which rows they actually move.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.api.deps import get_current_user
from app.core.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError
from app.core.security import hash_password, verify_password
from app.models.audit import AuditLog
from app.models.claim import Claim
from app.models.enums import (
    ClaimStatus,
    ClaimType,
    MfaMethod,
    PaymentFrequency,
    PolicyStatus,
    PolicyType,
    UserRole,
)
from app.models.policy import Policy
from app.models.user import User
from app.schemas.staff import StaffCreate, StaffDeactivate, StaffUpdate
from app.services import auth_service, email_service, staff_service
from tests.memory_db import MemoryDB
from tests.test_mfa import FakeRedis

STAFF = [UserRole.agent, UserRole.adjuster, UserRole.manager, UserRole.super_admin]
NON_ADMINS = [UserRole.customer, UserRole.agent, UserRole.adjuster, UserRole.manager]


class Outbox:
    def __init__(self) -> None:
        self.sent: list[dict[str, str]] = []
        self.ok = True

    async def send_email(self, *, to: str, subject: str, body: str) -> bool:
        self.sent.append({"to": to, "subject": subject, "body": body})
        return self.ok


@pytest.fixture(autouse=True)
def outbox(monkeypatch: pytest.MonkeyPatch) -> Outbox:
    box = Outbox()
    monkeypatch.setattr(email_service, "send_email", box.send_email)
    return box


_seq = iter(range(1, 10_000))


def person(
    role: UserRole, *, active: bool = True, last: str = "Lee", first: str = "Pat", **kw
) -> User:
    n = next(_seq)
    fields = {
        "id": uuid.uuid4(),
        "email": f"{role.value}{n}@insureco.com",
        "hashed_password": hash_password("Old-passw0rd!"),
        "first_name": first,
        "last_name": last,
        "phone": None,
        "role": role,
        "is_active": active,
        "must_reset_password": False,
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
    }
    fields.update(kw)
    return User(**fields)


def policy(agent: User | None, status: PolicyStatus = PolicyStatus.active) -> Policy:
    return Policy(
        id=uuid.uuid4(),
        policy_number=f"AUTO-2026-{next(_seq):06d}",
        customer_id=uuid.uuid4(),
        policy_type=PolicyType.auto,
        status=status,
        effective_date=date.today() - timedelta(days=30),
        expiration_date=date.today() + timedelta(days=335),
        annual_premium=Decimal("1200.00"),
        payment_frequency=PaymentFrequency.monthly,
        agent_id=agent.id if agent else None,
    )


def claim(adjuster: User | None, status: ClaimStatus = ClaimStatus.investigating) -> Claim:
    return Claim(
        id=uuid.uuid4(),
        claim_number=f"CLM-2026-{next(_seq):06d}",
        policy_id=uuid.uuid4(),
        customer_id=uuid.uuid4(),
        claim_type=ClaimType.auto_collision,
        incident_date=date(2026, 6, 1),
        reported_date=date(2026, 6, 2),
        description="Rear-ended at a light.",
        status=status,
        fraud_flag=False,
        adjuster_id=adjuster.id if adjuster else None,
    )


def audits(db: MemoryDB) -> list[AuditLog]:
    return db.added_of(AuditLog)


def new_staff(role: UserRole = UserRole.agent, email: str = "new.hire@insureco.com"):
    return StaffCreate(email=email, first_name="Nia", last_name="Hart", role=role)


# --------------------------------------------------------------------------- #
# Schemas: the customer role can never be granted through staff admin          #
# --------------------------------------------------------------------------- #
def test_staff_create_refuses_the_customer_role() -> None:
    with pytest.raises(ValidationError):
        StaffCreate(email="x@insureco.com", first_name="A", last_name="B", role="customer")


def test_staff_update_refuses_the_customer_role() -> None:
    with pytest.raises(ValidationError):
        StaffUpdate(role=UserRole.customer)
    assert StaffUpdate(role=None).role is None


# --------------------------------------------------------------------------- #
# create_staff                                                                 #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("role", NON_ADMINS)
async def test_only_a_super_admin_creates_staff(role: UserRole, outbox: Outbox) -> None:
    db = MemoryDB()
    with pytest.raises(ForbiddenError):
        await staff_service.create_staff(db, person(role), new_staff(UserRole.manager))
    assert db.rows(User) == []
    assert db.commits == 0
    assert outbox.sent == []


async def test_create_refuses_an_email_already_in_use(outbox: Outbox) -> None:
    taken = person(UserRole.customer, email="new.hire@insureco.com")
    db = MemoryDB(taken)
    with pytest.raises(ConflictError) as exc:
        await staff_service.create_staff(db, person(UserRole.super_admin), new_staff())
    assert exc.value.code == "EMAIL_TAKEN"
    assert db.rows(User) == [taken]
    assert outbox.sent == []


@pytest.mark.parametrize("role", STAFF)
async def test_create_issues_a_temp_password_that_must_be_reset(
    role: UserRole, outbox: Outbox
) -> None:
    admin = person(UserRole.super_admin)
    db = MemoryDB(admin)

    result = await staff_service.create_staff(db, admin, new_staff(role))

    created = db.added_of(User)
    assert len(created) == 1
    user = created[0]
    assert user.role == role
    assert user.is_active is True
    assert user.must_reset_password is True
    # The returned temp password is the one that was hashed; the hash is not it.
    assert verify_password(result.temporary_password, user.hashed_password)
    assert result.temporary_password not in user.hashed_password
    assert result.user.id == user.id and result.email_sent is True
    assert db.commits == 1

    (entry,) = audits(db)
    assert entry.action == "user.created"
    assert entry.entity_id == user.id
    assert entry.actor_id == admin.id
    assert entry.new_value["email"] == "new.hire@insureco.com"
    assert entry.new_value["role"] == role.value
    # The audit scrubber redacts any ``*password*`` key, even this boolean.
    assert set(entry.new_value) == {"email", "role", "must_reset_password"}
    # The credential itself never reaches the audit trail.
    assert result.temporary_password not in repr(entry.new_value)

    (mail,) = outbox.sent
    assert mail["to"] == "new.hire@insureco.com"
    assert result.temporary_password in mail["body"]


async def test_create_reports_a_failed_invite_email(outbox: Outbox) -> None:
    outbox.ok = False
    admin = person(UserRole.super_admin)
    db = MemoryDB(admin)
    result = await staff_service.create_staff(db, admin, new_staff())
    # The account still exists (committed before mailing); the UI shows the password.
    assert result.email_sent is False
    assert db.commits == 1
    assert len(db.added_of(User)) == 1


# --------------------------------------------------------------------------- #
# get / list / open_work                                                       #
# --------------------------------------------------------------------------- #
async def test_get_staff_user_hides_customers_and_unknown_ids() -> None:
    customer = person(UserRole.customer)
    db = MemoryDB(customer)
    for target in (customer.id, uuid.uuid4()):
        with pytest.raises(NotFoundError) as exc:
            await staff_service.get_staff_user(db, target)
        assert exc.value.code == "STAFF_NOT_FOUND"


async def test_list_staff_filters_sorts_and_counts() -> None:
    a = person(UserRole.agent, last="Zed")
    b = person(UserRole.agent, last="Abe")
    c = person(UserRole.agent, last="Moe", active=False)
    m = person(UserRole.manager, last="Kay")
    cust = person(UserRole.customer, last="Aaa")
    db = MemoryDB(a, b, c, m, cust)

    rows, total = await staff_service.list_staff(db)
    assert total == 4 and cust not in rows
    assert [u.last_name for u in rows] == ["Abe", "Kay", "Moe", "Zed"]

    rows, total = await staff_service.list_staff(db, role=UserRole.agent)
    assert total == 3 and {u.role for u in rows} == {UserRole.agent}

    rows, total = await staff_service.list_staff(
        db, role=UserRole.agent, include_inactive=False
    )
    assert total == 2 and rows == [b, a]

    rows, total = await staff_service.list_staff(db, page=2, per_page=3)
    assert total == 4 and rows == [a]


async def test_list_staff_rejects_the_customer_role_filter() -> None:
    with pytest.raises(AppError) as exc:
        await staff_service.list_staff(MemoryDB(), role=UserRole.customer)
    assert exc.value.code == "INVALID_ROLE"
    assert exc.value.status_code == 422


async def test_open_work_counts_only_live_book_and_open_claims() -> None:
    agent = person(UserRole.agent)
    adjuster = person(UserRole.adjuster)
    rows = [
        policy(agent, PolicyStatus.active),
        policy(agent, PolicyStatus.lapsed),
        policy(agent, PolicyStatus.under_review),
        policy(agent, PolicyStatus.cancelled),
        policy(agent, PolicyStatus.expired),
        policy(agent, PolicyStatus.draft),
        claim(adjuster, ClaimStatus.submitted),
        claim(adjuster, ClaimStatus.approved),
        claim(adjuster, ClaimStatus.disputed),
        claim(adjuster, ClaimStatus.paid),
        claim(adjuster, ClaimStatus.rejected),
        claim(adjuster, ClaimStatus.closed),
    ]
    db = MemoryDB(agent, adjuster, *rows)

    work = await staff_service.open_work(db, agent)
    assert (work.policies, work.open_claims) == (3, 0)
    assert work.requires_agent_reassign and not work.requires_adjuster_reassign

    work = await staff_service.open_work(db, adjuster)
    assert (work.policies, work.open_claims) == (0, 3)
    assert work.requires_adjuster_reassign and not work.requires_agent_reassign


async def test_open_work_for_a_manager_counts_both_kinds() -> None:
    manager = person(UserRole.manager)
    db = MemoryDB(manager, policy(manager), claim(manager))
    work = await staff_service.open_work(db, manager)
    assert (work.policies, work.open_claims) == (1, 1)
    assert work.requires_agent_reassign and work.requires_adjuster_reassign

    idle = await staff_service.open_work(MemoryDB(manager), manager)
    assert not idle.requires_agent_reassign and not idle.requires_adjuster_reassign


# --------------------------------------------------------------------------- #
# update_staff: who may, and the self / last-admin rails                        #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("role", NON_ADMINS)
async def test_only_a_super_admin_updates_staff(role: UserRole) -> None:
    target = person(UserRole.agent)
    db = MemoryDB(target)
    with pytest.raises(ForbiddenError):
        await staff_service.update_staff(
            db, person(role), target.id, StaffUpdate(role=UserRole.super_admin)
        )
    assert target.role == UserRole.agent
    assert db.commits == 0


async def test_update_cannot_reach_a_customer_account() -> None:
    admin = person(UserRole.super_admin)
    customer = person(UserRole.customer)
    db = MemoryDB(admin, customer)
    with pytest.raises(NotFoundError):
        await staff_service.update_staff(
            db, admin, customer.id, StaffUpdate(role=UserRole.manager)
        )
    assert customer.role == UserRole.customer


async def test_admin_cannot_change_their_own_role() -> None:
    admin = person(UserRole.super_admin)
    other_admin = person(UserRole.super_admin)
    db = MemoryDB(admin, other_admin)
    with pytest.raises(ForbiddenError):
        await staff_service.update_staff(db, admin, admin.id, StaffUpdate(role=UserRole.agent))
    assert admin.role == UserRole.super_admin
    assert db.commits == 0 and audits(db) == []


async def test_admin_may_edit_their_own_name_and_restate_their_role() -> None:
    admin = person(UserRole.super_admin)
    db = MemoryDB(admin)
    user = await staff_service.update_staff(
        db, admin, admin.id, StaffUpdate(first_name="Ana", role=UserRole.super_admin)
    )
    assert user.first_name == "Ana" and user.role == UserRole.super_admin
    (entry,) = audits(db)
    assert entry.action == "user.updated"  # not a role change
    assert entry.old_value["first_name"] == "Pat"
    assert entry.new_value["first_name"] == "Ana"


async def test_demoting_another_admin_is_allowed_while_one_remains() -> None:
    admin = person(UserRole.super_admin)
    other = person(UserRole.super_admin)
    db = MemoryDB(admin, other)
    user = await staff_service.update_staff(
        db, admin, other.id, StaffUpdate(role=UserRole.manager)
    )
    assert user.role == UserRole.manager
    (entry,) = audits(db)
    assert entry.action == "user.role_changed"
    assert entry.old_value["role"] == "super_admin"
    assert entry.new_value["role"] == "manager"


async def test_promoting_to_super_admin_is_audited_as_a_role_change() -> None:
    admin = person(UserRole.super_admin)
    manager = person(UserRole.manager)
    db = MemoryDB(admin, manager)
    promote = StaffUpdate(role=UserRole.super_admin)
    await staff_service.update_staff(db, admin, manager.id, promote)
    assert manager.role == UserRole.super_admin
    assert [a.action for a in audits(db)] == ["user.role_changed"]
    assert db.commits == 1


async def test_last_active_super_admin_cannot_be_demoted() -> None:
    # Defence in depth: the actor would normally be a second active admin, so this
    # only fires if the actor's row is stale. Simulate with an actor not in the DB.
    target = person(UserRole.super_admin)
    db = MemoryDB(target)
    with pytest.raises(AppError) as exc:
        await staff_service.update_staff(
            db, person(UserRole.super_admin), target.id, StaffUpdate(role=UserRole.agent)
        )
    assert exc.value.code == "LAST_SUPER_ADMIN" and exc.value.status_code == 409
    assert target.role == UserRole.super_admin
    assert db.commits == 0


async def test_count_locks_active_admin_ids_in_order() -> None:
    db = MemoryDB(
        person(UserRole.super_admin),
        person(UserRole.super_admin, active=False),
        person(UserRole.agent),
    )
    db.scalars = AsyncMock(wraps=db.scalars)
    assert await staff_service._count_active_super_admins(db) == 1
    db.scalars.assert_awaited_once()
    stmt = db.scalars.await_args.args[0]
    assert list(stmt.selected_columns) == [User.__table__.c.id]
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert sql.endswith(f"ORDER BY {User.__tablename__}.id FOR NO KEY UPDATE")


async def test_demoting_an_inactive_admin_is_not_blocked_by_the_last_admin_rail() -> None:
    admin = person(UserRole.super_admin)
    former = person(UserRole.super_admin, active=False)
    db = MemoryDB(admin, former)
    try:
        demote = StaffUpdate(role=UserRole.agent)
        await staff_service.update_staff(db, admin, former.id, demote)
    except AppError as exc:
        refused: AppError | None = exc
    else:
        refused = None
    assert refused is None, f"refused with {refused.code if refused else None}"
    assert former.role == UserRole.agent


# --------------------------------------------------------------------------- #
# update_staff: reassignment when leaving a role that owns work                #
# --------------------------------------------------------------------------- #
async def test_agent_leaving_the_role_must_hand_over_the_live_book() -> None:
    admin = person(UserRole.super_admin)
    agent = person(UserRole.agent)
    book = [policy(agent), policy(agent, PolicyStatus.lapsed)]
    db = MemoryDB(admin, agent, *book)

    with pytest.raises(AppError) as exc:
        move = StaffUpdate(role=UserRole.adjuster)
        await staff_service.update_staff(db, admin, agent.id, move)
    assert exc.value.code == "REASSIGN_REQUIRED" and exc.value.status_code == 409
    assert "2 policy" in exc.value.message
    assert agent.role == UserRole.agent
    assert all(p.agent_id == agent.id for p in book)
    assert db.commits == 0 and audits(db) == []


async def test_agent_role_change_moves_only_the_live_book() -> None:
    admin = person(UserRole.super_admin)
    agent = person(UserRole.agent)
    heir = person(UserRole.agent)
    live = [
        policy(agent, PolicyStatus.active),
        policy(agent, PolicyStatus.lapsed),
        policy(agent, PolicyStatus.under_review),
    ]
    history = [policy(agent, PolicyStatus.cancelled), policy(agent, PolicyStatus.expired)]
    someone_elses = policy(heir)
    db = MemoryDB(admin, agent, heir, *live, *history, someone_elses)

    await staff_service.update_staff(
        db,
        admin,
        agent.id,
        StaffUpdate(role=UserRole.adjuster, reassign_agent_id=heir.id),
    )

    assert agent.role == UserRole.adjuster
    assert all(p.agent_id == heir.id for p in live)
    # Closed business keeps its historical agent.
    assert all(p.agent_id == agent.id for p in history)
    assert someone_elses.agent_id == heir.id
    moved = [e for e in audits(db) if e.entity_type == "policy"]
    assert sorted(e.entity_id for e in moved) == sorted(p.id for p in live)
    for event in moved:
        assert event.actor_id == admin.id and event.actor_role == admin.role
        assert event.old_value == {"agent_id": str(agent.id)}
        assert event.new_value == {"agent_id": str(heir.id)}
    [entry] = [e for e in audits(db) if e.entity_type == "user"]
    assert entry.action == "user.role_changed"
    assert entry.new_value["reassign_agent_id"] == str(heir.id)
    assert entry.new_value["reassign_adjuster_id"] is None
    assert db.commits == 1


async def test_adjuster_role_change_moves_only_open_claims() -> None:
    admin = person(UserRole.super_admin)
    adjuster = person(UserRole.adjuster)
    heir = person(UserRole.adjuster)
    open_ = [claim(adjuster, s) for s in staff_service.OPEN_CLAIM_STATUSES]
    done = [claim(adjuster, s) for s in (ClaimStatus.paid, ClaimStatus.closed)]
    db = MemoryDB(admin, adjuster, heir, *open_, *done)

    await staff_service.update_staff(
        db,
        admin,
        adjuster.id,
        StaffUpdate(role=UserRole.agent, reassign_adjuster_id=heir.id),
    )

    assert adjuster.role == UserRole.agent
    assert all(c.adjuster_id == heir.id for c in open_)
    assert all(c.adjuster_id == adjuster.id for c in done)


async def test_role_change_without_open_work_needs_no_reassignment() -> None:
    admin = person(UserRole.super_admin)
    agent = person(UserRole.agent)
    db = MemoryDB(admin, agent, policy(agent, PolicyStatus.expired))
    await staff_service.update_staff(db, admin, agent.id, StaffUpdate(role=UserRole.manager))
    assert agent.role == UserRole.manager
    assert db.executed == []


async def test_manager_holding_a_book_must_hand_it_over_before_a_role_change() -> None:
    admin = person(UserRole.super_admin)
    manager = person(UserRole.manager)
    db = MemoryDB(admin, manager, policy(manager), claim(manager))
    with pytest.raises(AppError) as exc:
        await staff_service.update_staff(
            db,
            admin,
            manager.id,
            StaffUpdate(role=UserRole.adjuster, reassign_adjuster_id=uuid.uuid4()),
        )
    # Policies are checked first, so the missing agent target is what is reported.
    assert exc.value.code == "REASSIGN_REQUIRED"
    assert manager.role == UserRole.manager


async def test_work_cannot_be_reassigned_to_the_departing_employee() -> None:
    admin = person(UserRole.super_admin)
    agent = person(UserRole.agent)
    db = MemoryDB(admin, agent, policy(agent))
    with pytest.raises(AppError) as exc:
        await staff_service.update_staff(
            db,
            admin,
            agent.id,
            StaffUpdate(role=UserRole.manager, reassign_agent_id=agent.id),
        )
    assert exc.value.code == "INVALID_REASSIGN_TARGET"
    assert agent.role == UserRole.agent


def _bad_targets() -> list[tuple[str, User | None]]:
    return [
        ("unknown", None),
        ("inactive agent", person(UserRole.agent, active=False)),
        ("adjuster", person(UserRole.adjuster)),
        ("customer", person(UserRole.customer)),
    ]


@pytest.mark.parametrize(("label", "target"), _bad_targets(), ids=lambda v: str(v)[:20])
async def test_a_book_only_goes_to_an_active_agent_or_manager(
    label: str, target: User | None
) -> None:
    admin = person(UserRole.super_admin)
    agent = person(UserRole.agent)
    book = policy(agent)
    rows = [admin, agent, book] + ([target] if target else [])
    db = MemoryDB(*rows)
    with pytest.raises(AppError) as exc:
        await staff_service.update_staff(
            db,
            admin,
            agent.id,
            StaffUpdate(
                role=UserRole.manager,
                reassign_agent_id=target.id if target else uuid.uuid4(),
            ),
        )
    assert exc.value.code == "INVALID_REASSIGN_TARGET" and exc.value.status_code == 422
    assert book.agent_id == agent.id
    assert db.commits == 0


@pytest.mark.parametrize("heir_role", [UserRole.manager, UserRole.super_admin])
async def test_a_manager_or_admin_may_hold_a_book_during_handoff(heir_role: UserRole) -> None:
    admin = person(UserRole.super_admin)
    agent = person(UserRole.agent)
    heir = person(heir_role)
    book = policy(agent)
    db = MemoryDB(admin, agent, heir, book)
    await staff_service.update_staff(
        db, admin, agent.id, StaffUpdate(role=UserRole.adjuster, reassign_agent_id=heir.id)
    )
    assert book.agent_id == heir.id


async def test_an_agent_cannot_take_over_an_adjusters_queue() -> None:
    admin = person(UserRole.super_admin)
    adjuster = person(UserRole.adjuster)
    agent = person(UserRole.agent)
    open_claim = claim(adjuster)
    db = MemoryDB(admin, adjuster, agent, open_claim)
    with pytest.raises(AppError) as exc:
        await staff_service.update_staff(
            db,
            admin,
            adjuster.id,
            StaffUpdate(role=UserRole.manager, reassign_adjuster_id=agent.id),
        )
    assert exc.value.code == "INVALID_REASSIGN_TARGET"
    assert open_claim.adjuster_id == adjuster.id


async def test_phone_edit_resets_verification() -> None:
    admin = person(UserRole.super_admin)
    agent = person(UserRole.agent, phone="+15550000001", phone_verified_at=datetime.now(UTC))
    db = MemoryDB(admin, agent)
    await staff_service.update_staff(db, admin, agent.id, StaffUpdate(phone="+15550000002"))
    assert agent.phone == "+15550000002"
    assert agent.phone_verified_at is None
    (entry,) = audits(db)
    assert entry.action == "user.updated"


async def test_phone_used_for_sms_2fa_cannot_be_swapped_by_an_admin() -> None:
    admin = person(UserRole.super_admin)
    agent = person(UserRole.agent, phone="+15550000001", mfa_method=MfaMethod.sms)
    db = MemoryDB(admin, agent)
    with pytest.raises(ConflictError) as exc:
        swap = StaffUpdate(phone="+15559999999")
        await staff_service.update_staff(db, admin, agent.id, swap)
    assert exc.value.code == "PHONE_USED_FOR_MFA"
    assert agent.phone == "+15550000001"
    assert db.commits == 0


# --------------------------------------------------------------------------- #
# deactivate / reactivate                                                      #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("role", NON_ADMINS)
async def test_only_a_super_admin_deactivates(role: UserRole) -> None:
    target = person(UserRole.agent)
    db = MemoryDB(target)
    with pytest.raises(ForbiddenError):
        await staff_service.deactivate_staff(db, person(role), target.id, StaffDeactivate())
    assert target.is_active is True


async def test_admin_cannot_deactivate_themselves() -> None:
    admin = person(UserRole.super_admin)
    db = MemoryDB(admin, person(UserRole.super_admin))
    with pytest.raises(ForbiddenError):
        await staff_service.deactivate_staff(db, admin, admin.id, StaffDeactivate())
    assert admin.is_active is True


async def test_deactivating_twice_is_a_conflict() -> None:
    admin = person(UserRole.super_admin)
    gone = person(UserRole.agent, active=False)
    db = MemoryDB(admin, gone)
    with pytest.raises(AppError) as exc:
        await staff_service.deactivate_staff(db, admin, gone.id, StaffDeactivate())
    assert exc.value.code == "ALREADY_INACTIVE" and exc.value.status_code == 409


async def test_last_active_super_admin_cannot_be_deactivated() -> None:
    target = person(UserRole.super_admin)
    db = MemoryDB(target)  # stale actor not counted, as above
    with pytest.raises(AppError) as exc:
        await staff_service.deactivate_staff(
            db, person(UserRole.super_admin), target.id, StaffDeactivate()
        )
    assert exc.value.code == "LAST_SUPER_ADMIN"
    assert target.is_active is True


async def test_another_admin_can_be_deactivated_while_one_remains() -> None:
    admin = person(UserRole.super_admin)
    other = person(UserRole.super_admin)
    db = MemoryDB(admin, other)
    await staff_service.deactivate_staff(db, admin, other.id, StaffDeactivate())
    assert other.is_active is False


async def test_agent_with_a_live_book_is_not_deactivated_without_a_handoff() -> None:
    admin = person(UserRole.super_admin)
    agent = person(UserRole.agent)
    book = policy(agent)
    db = MemoryDB(admin, agent, book)
    with pytest.raises(AppError) as exc:
        await staff_service.deactivate_staff(db, admin, agent.id, StaffDeactivate())
    assert exc.value.code == "REASSIGN_REQUIRED"
    assert agent.is_active is True
    assert book.agent_id == agent.id
    assert db.commits == 0


async def test_deactivation_hands_over_work_and_is_audited() -> None:
    admin = person(UserRole.super_admin)
    adjuster = person(UserRole.adjuster)
    heir = person(UserRole.adjuster)
    open_claim = claim(adjuster, ClaimStatus.info_requested)
    paid_claim = claim(adjuster, ClaimStatus.paid)
    db = MemoryDB(admin, adjuster, heir, open_claim, paid_claim)

    user = await staff_service.deactivate_staff(
        db, admin, adjuster.id, StaffDeactivate(reassign_adjuster_id=heir.id)
    )

    assert user.is_active is False
    assert open_claim.adjuster_id == heir.id
    assert paid_claim.adjuster_id == adjuster.id
    [moved, entry] = audits(db)
    assert moved.entity_type == "claim" and moved.entity_id == open_claim.id
    assert moved.actor_id == admin.id and moved.actor_role == admin.role
    assert moved.old_value == {"adjuster_id": str(adjuster.id)}
    assert moved.new_value == {"adjuster_id": str(heir.id)}
    assert entry.action == "user.deactivated"
    assert entry.old_value == {"is_active": True, "role": "adjuster"}
    assert entry.new_value["is_active"] is False
    assert entry.new_value["reassign_adjuster_id"] == str(heir.id)
    assert db.commits == 1


async def test_agent_with_only_closed_business_deactivates_freely() -> None:
    admin = person(UserRole.super_admin)
    agent = person(UserRole.agent)
    db = MemoryDB(admin, agent, policy(agent, PolicyStatus.cancelled))
    await staff_service.deactivate_staff(db, admin, agent.id, StaffDeactivate())
    assert agent.is_active is False
    assert db.executed == []


async def test_deactivated_staff_lose_api_access_immediately() -> None:
    admin = person(UserRole.super_admin)
    agent = person(UserRole.agent)
    db = MemoryDB(admin, agent)
    tokens = auth_service._build_token_pair(agent)
    await staff_service.deactivate_staff(db, admin, agent.id, StaffDeactivate())
    with pytest.raises(HTTPException) as exc:
        await get_current_user(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=tokens.access_token),
            db,
            FakeRedis(),
        )
    assert exc.value.status_code == 403


@pytest.mark.parametrize("role", NON_ADMINS)
async def test_only_a_super_admin_reactivates(role: UserRole) -> None:
    gone = person(UserRole.agent, active=False)
    db = MemoryDB(gone)
    with pytest.raises(ForbiddenError):
        await staff_service.reactivate_staff(db, person(role), gone.id)
    assert gone.is_active is False


async def test_reactivation_is_audited_and_single_shot() -> None:
    admin = person(UserRole.super_admin)
    gone = person(UserRole.agent, active=False)
    db = MemoryDB(admin, gone)

    await staff_service.reactivate_staff(db, admin, gone.id)
    assert gone.is_active is True
    (entry,) = audits(db)
    assert entry.action == "user.reactivated"
    assert (entry.old_value, entry.new_value) == ({"is_active": False}, {"is_active": True})

    with pytest.raises(AppError) as exc:
        await staff_service.reactivate_staff(db, admin, gone.id)
    assert exc.value.code == "ALREADY_ACTIVE"


# --------------------------------------------------------------------------- #
# reset_temp_password                                                          #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("role", NON_ADMINS)
async def test_only_a_super_admin_resets_staff_passwords(role: UserRole) -> None:
    target = person(UserRole.manager)
    before = target.hashed_password
    db = MemoryDB(target)
    with pytest.raises(ForbiddenError):
        await staff_service.reset_temp_password(db, person(role), target.id)
    assert target.hashed_password == before


async def test_no_password_reset_for_a_deactivated_account(outbox: Outbox) -> None:
    admin = person(UserRole.super_admin)
    gone = person(UserRole.agent, active=False)
    db = MemoryDB(admin, gone)
    with pytest.raises(AppError) as exc:
        await staff_service.reset_temp_password(db, admin, gone.id)
    assert exc.value.code == "ACCOUNT_INACTIVE"
    assert outbox.sent == []


async def test_reset_replaces_the_password_and_kills_old_sessions(outbox: Outbox) -> None:
    admin = person(UserRole.super_admin)
    agent = person(UserRole.agent)
    db = MemoryDB(admin, agent)
    stolen = auth_service._build_token_pair(agent)

    result = await staff_service.reset_temp_password(db, admin, agent.id)

    assert verify_password(result.temporary_password, agent.hashed_password)
    assert not verify_password("Old-passw0rd!", agent.hashed_password)
    assert agent.must_reset_password is True
    (entry,) = audits(db)
    assert entry.action == "user.password_reset"
    assert set(entry.new_value) == {"must_reset_password"}
    (mail,) = outbox.sent
    assert mail["to"] == agent.email and result.temporary_password in mail["body"]

    # The admin endpoint promises "revokes existing sessions": the token's
    # password fingerprint no longer matches.
    with pytest.raises(HTTPException) as exc:
        await get_current_user(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=stolen.access_token),
            db,
            FakeRedis(),
        )
    assert exc.value.status_code == 401


async def test_transfer_locks_both_staff_in_id_order() -> None:
    admin = person(UserRole.super_admin)
    source, target = person(UserRole.agent), person(UserRole.agent)
    db = MemoryDB(admin, source, target, policy(source))
    db.scalars = AsyncMock(wraps=db.scalars)
    await staff_service.deactivate_staff(
        db, admin, source.id, StaffDeactivate(reassign_agent_id=target.id)
    )
    stmt = db.scalars.await_args_list[0].args[0]
    assert str(stmt).endswith(f"ORDER BY {User.__tablename__}.id FOR UPDATE")
    assert stmt.get_execution_options()["populate_existing"]
    assert {source.id, target.id} <= {u.id for u in db._select(stmt)}


async def test_staff_pages_break_name_ties_by_id() -> None:
    first = person(UserRole.agent, id=uuid.UUID(int=1))
    second = person(UserRole.agent, id=uuid.UUID(int=2))
    db = MemoryDB(second, first)
    assert await staff_service.list_staff(db, page=1, per_page=1) == ([first], 2)
    assert await staff_service.list_staff(db, page=2, per_page=1) == ([second], 2)
