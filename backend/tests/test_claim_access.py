"""Claim-by-id routes enforce the same scope as the claims list.

specs.md §10 "Authorization": adjusters can only act on claims assigned to
them. ``list_claims`` already filtered adjusters to ``adjuster_id == me``; these
tests pin every claim-by-id route (and the claim-document routes) to that scope.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.api.v1.endpoints import claims as claims_api
from app.core.exceptions import ForbiddenError
from app.models.claim import Claim
from app.models.customer import Customer
from app.models.document import Document
from app.models.enums import (
    ClaimNoteType,
    ClaimStatus,
    ClaimType,
    DocumentOwnerType,
    DocumentType,
    UserRole,
)
from app.models.user import User
from app.schemas.claim import (
    ClaimApprove,
    ClaimAssign,
    ClaimDispute,
    ClaimNoteCreate,
    ClaimReject,
    ClaimResolveDispute,
)
from app.schemas.document import DocumentCreate, DocumentPresignRequest
from app.services import claim_service, document_service
from app.workers import tasks as worker_tasks


class _Rows:
    def all(self) -> list[object]:
        return []


class FakeSession:
    """Answers every ``scalar`` with the next queued row, then the last one."""

    def __init__(self, *rows: object) -> None:
        self.rows = list(rows)
        self.added: list[object] = []
        self.commits = 0

    async def execute(self, statement: object) -> None:
        assert "pg_advisory_xact_lock" in str(statement)

    async def scalar(self, _statement: object) -> object:
        return self.rows.pop(0) if len(self.rows) > 1 else self.rows[0]

    async def scalars(self, _statement: object) -> _Rows:
        return _Rows()

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj: object) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()  # type: ignore[attr-defined]
        if getattr(obj, "created_at", None) is None:
            obj.created_at = datetime.now(UTC)  # type: ignore[attr-defined]


def make_user(role: UserRole) -> User:
    return User(
        id=uuid.uuid4(),
        email=f"{role.value}@example.com",
        hashed_password="x",
        first_name="Pat",
        last_name="Lee",
        role=role,
        is_active=True,
    )


def make_claim(
    status: ClaimStatus = ClaimStatus.assigned, adjuster_id: uuid.UUID | None = None
) -> Claim:
    now = datetime.now(UTC)
    return Claim(
        id=uuid.uuid4(),
        claim_number="CLM-2026-000001",
        policy_id=uuid.uuid4(),
        customer_id=uuid.uuid4(),
        claim_type=ClaimType.auto_collision,
        incident_date=date(2026, 6, 1),
        reported_date=date(2026, 6, 2),
        description="Rear-ended at a light.",
        status=status,
        fraud_flag=False,
        adjuster_id=adjuster_id,
        created_at=now,
        updated_at=now,
    )


def make_document(claim: Claim) -> Document:
    return Document(
        id=uuid.uuid4(),
        owner_type=DocumentOwnerType.claim,
        owner_id=claim.id,
        document_type=DocumentType.vehicle_photo,
        file_name="damage.jpg",
        storage_bucket=document_service.bucket_for(DocumentOwnerType.claim),
        storage_key=f"claim/{claim.id}/damage.jpg",
        is_verified=False,
    )


@pytest.fixture(autouse=True)
def _no_background_work(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_tasks, "enqueue", lambda *a, **k: None)


Call = Callable[[uuid.UUID, User, FakeSession], Awaitable[Any]]

# Every claim-by-id route an adjuster can reach, called the way FastAPI would.
_CLAIM_ROUTES: dict[str, Call] = {
    "GET /claims/{id}": lambda cid, u, db: claims_api.get_claim(cid, u, db),
    "GET /claims/{id}/notes": lambda cid, u, db: claims_api.get_notes(cid, u, db),
    "GET /claims/{id}/documents": lambda cid, u, db: claims_api.list_claim_documents(
        cid, u, db
    ),
    "POST /claims/{id}/investigate": lambda cid, u, db: claims_api.investigate_claim(
        cid, u, db
    ),
    "POST /claims/{id}/request-info": lambda cid, u, db: claims_api.request_info(
        cid, ClaimReject(reason="Need photos"), u, db
    ),
    "POST /claims/{id}/approve": lambda cid, u, db: claims_api.approve_claim(
        cid, ClaimApprove(approved_amount=Decimal("500")), u, db
    ),
    "POST /claims/{id}/reject": lambda cid, u, db: claims_api.reject_claim(
        cid, ClaimReject(reason="Not covered"), u, db
    ),
    "POST /claims/{id}/close": lambda cid, u, db: claims_api.close_claim(cid, u, db),
    "POST /claims/{id}/notes": lambda cid, u, db: claims_api.add_note(
        cid, ClaimNoteCreate(body="Called the shop", note_type=ClaimNoteType.internal), u, db
    ),
}


@pytest.mark.parametrize("route", sorted(_CLAIM_ROUTES))
@pytest.mark.parametrize("assigned_to", ["someone_else", "nobody"])
async def test_adjuster_cannot_reach_a_claim_not_assigned_to_them(
    route: str, assigned_to: str
) -> None:
    adjuster = make_user(UserRole.adjuster)
    other = uuid.uuid4() if assigned_to == "someone_else" else None
    claim = make_claim(adjuster_id=other)
    db = FakeSession(claim)

    with pytest.raises(ForbiddenError):
        await _CLAIM_ROUTES[route](claim.id, adjuster, db)

    assert db.commits == 0
    assert db.added == []
    assert claim.status == ClaimStatus.assigned
    assert claim.adjuster_id == other


async def test_scope_is_checked_before_status_so_403_does_not_leak_status() -> None:
    # A closed claim would 409 on approve; an outsider must get 403 instead.
    adjuster = make_user(UserRole.adjuster)
    claim = make_claim(status=ClaimStatus.closed, adjuster_id=uuid.uuid4())

    with pytest.raises(ForbiddenError):
        await claim_service.approve_claim(
            FakeSession(claim), claim.id, adjuster, ClaimApprove(approved_amount=Decimal("1"))
        )


@pytest.mark.parametrize(
    "route",
    ["GET /claims/{id}", "GET /claims/{id}/notes", "GET /claims/{id}/documents"],
)
async def test_assigned_adjuster_can_read_their_claim(route: str) -> None:
    adjuster = make_user(UserRole.adjuster)
    claim = make_claim(adjuster_id=adjuster.id)

    result = await _CLAIM_ROUTES[route](claim.id, adjuster, FakeSession(claim))

    assert result["success"] is True


async def test_assigned_adjuster_can_investigate_and_add_notes() -> None:
    adjuster = make_user(UserRole.adjuster)
    claim = make_claim(adjuster_id=adjuster.id)
    db = FakeSession(claim)

    await _CLAIM_ROUTES["POST /claims/{id}/investigate"](claim.id, adjuster, db)
    assert claim.status == ClaimStatus.investigating

    await _CLAIM_ROUTES["POST /claims/{id}/notes"](claim.id, adjuster, db)
    assert db.commits == 2


async def test_assigned_adjuster_can_close_their_finished_claim() -> None:
    adjuster = make_user(UserRole.adjuster)
    claim = make_claim(status=ClaimStatus.rejected, adjuster_id=adjuster.id)

    await _CLAIM_ROUTES["POST /claims/{id}/close"](claim.id, adjuster, FakeSession(claim))

    assert claim.status == ClaimStatus.closed


@pytest.mark.parametrize("role", [UserRole.agent, UserRole.manager, UserRole.super_admin])
async def test_other_staff_still_see_any_claim(role: UserRole) -> None:
    claim = make_claim(adjuster_id=None)

    result = await claims_api.get_claim(claim.id, make_user(role), FakeSession(claim))

    assert result["success"] is True


async def test_manager_can_still_act_on_any_claim() -> None:
    manager = make_user(UserRole.manager)
    claim = make_claim(adjuster_id=uuid.uuid4())

    await claims_api.investigate_claim(claim.id, manager, FakeSession(claim))

    assert claim.status == ClaimStatus.investigating


async def test_manager_assigns_unassigned_claim_and_adjuster_then_has_access() -> None:
    manager = make_user(UserRole.manager)
    adjuster = make_user(UserRole.adjuster)
    claim = make_claim(status=ClaimStatus.submitted, adjuster_id=None)

    with pytest.raises(ForbiddenError):
        await claims_api.get_claim(claim.id, adjuster, FakeSession(claim))

    await claims_api.assign_claim(
        claim.id, ClaimAssign(adjuster_id=adjuster.id), manager, FakeSession(claim, adjuster)
    )
    assert claim.adjuster_id == adjuster.id
    assert claim.status == ClaimStatus.assigned

    result = await claims_api.get_claim(claim.id, adjuster, FakeSession(claim))
    assert result["data"].adjuster_id == adjuster.id


@pytest.mark.parametrize("initial", [ClaimStatus.submitted, ClaimStatus.assigned])
async def test_assignment_audits_manager_and_both_adjusters(initial):
    manager = make_user(UserRole.manager)
    adjuster = make_user(UserRole.adjuster)
    previous = uuid.uuid4() if initial == ClaimStatus.assigned else None
    claim = make_claim(status=initial, adjuster_id=previous)
    db = FakeSession(claim, adjuster)
    await claims_api.assign_claim(claim.id, ClaimAssign(adjuster_id=adjuster.id), manager, db)
    (event,) = [row for row in db.added if getattr(row, "action", None) == "claim.assigned"]
    assert (event.entity_type, event.entity_id) == ("claim", claim.id)
    assert (event.actor_id, event.actor_role) == (manager.id, manager.role)
    assert event.old_value == {
        "status": initial.value,
        "adjuster_id": str(previous) if previous else None,
    }
    assert event.new_value == {"status": "assigned", "adjuster_id": str(adjuster.id)}
    assert db.commits == 1


async def test_reassignment_removes_previous_adjusters_access() -> None:
    first, second = make_user(UserRole.adjuster), make_user(UserRole.adjuster)
    claim = make_claim(adjuster_id=first.id)

    await claim_service.assign_claim(
        FakeSession(claim, second), claim.id, second.id, make_user(UserRole.manager)
    )

    with pytest.raises(ForbiddenError):
        await claims_api.get_claim(claim.id, first, FakeSession(claim))


async def test_manager_only_routes_still_work_for_managers() -> None:
    manager = make_user(UserRole.manager)
    disputed = make_claim(status=ClaimStatus.disputed, adjuster_id=uuid.uuid4())
    await claim_service.resolve_dispute(
        FakeSession(disputed),
        disputed.id,
        manager,
        ClaimResolveDispute(uphold_rejection=True),
    )
    assert disputed.status == ClaimStatus.rejected

    approved = make_claim(status=ClaimStatus.approved, adjuster_id=uuid.uuid4())
    approved.approved_amount = Decimal("250")
    await claim_service.pay_claim(FakeSession(approved), approved.id, manager)
    assert approved.status == ClaimStatus.paid


async def test_customer_cannot_open_someone_elses_claim() -> None:
    from app.models.customer import Customer

    me = make_user(UserRole.customer)
    claim = make_claim()
    db = FakeSession(claim, Customer(id=uuid.uuid4(), user_id=me.id))

    with pytest.raises(ForbiddenError):
        await claim_service.dispute_claim(db, claim.id, me, ClaimDispute(reason="x").reason)


# --- claim documents (/api/v1/documents with owner_type=claim) -------------


async def test_unassigned_adjuster_cannot_list_or_upload_claim_documents() -> None:
    adjuster = make_user(UserRole.adjuster)
    claim = make_claim(adjuster_id=uuid.uuid4())
    bucket = document_service.bucket_for(DocumentOwnerType.claim)

    with pytest.raises(ForbiddenError):
        await document_service.list_documents(
            FakeSession(claim),
            adjuster,
            owner_type=DocumentOwnerType.claim,
            owner_id=claim.id,
        )
    with pytest.raises(ForbiddenError):
        await document_service.presign_upload(
            FakeSession(claim),
            adjuster,
            DocumentPresignRequest(
                owner_type=DocumentOwnerType.claim,
                owner_id=claim.id,
                document_type=DocumentType.vehicle_photo,
                file_name="a.jpg",
                mime_type="image/jpeg",
                file_size_bytes=10,
            ),
        )
    with pytest.raises(ForbiddenError):
        await document_service.record_document(
            FakeSession(claim),
            adjuster,
            DocumentCreate(
                owner_type=DocumentOwnerType.claim,
                owner_id=claim.id,
                document_type=DocumentType.vehicle_photo,
                file_name="a.jpg",
                storage_bucket=bucket,
                storage_key=f"claim/{claim.id}/a.jpg",
            ),
        )


async def test_unassigned_adjuster_cannot_download_or_verify_claim_document() -> None:
    adjuster = make_user(UserRole.adjuster)
    claim = make_claim(adjuster_id=uuid.uuid4())
    document = make_document(claim)

    with pytest.raises(ForbiddenError):
        await document_service.build_download(
            FakeSession(document, claim), document.id, adjuster
        )
    db = FakeSession(document, claim)
    with pytest.raises(ForbiddenError):
        await document_service.verify_document(db, document.id, adjuster)
    assert document.is_verified is False
    assert db.commits == 0


async def test_assigned_adjuster_can_verify_claim_document() -> None:
    adjuster = make_user(UserRole.adjuster)
    claim = make_claim(adjuster_id=adjuster.id)
    document = make_document(claim)

    await document_service.verify_document(FakeSession(document, claim), document.id, adjuster)

    assert document.is_verified is True


async def _dispute(claim: Claim, customer: User, db: FakeSession) -> Any:
    claim.status = ClaimStatus.rejected
    return await claims_api.dispute_claim(
        claim.id, ClaimDispute(reason="New photos"), customer, db
    )


@pytest.mark.parametrize("route", ["get", "dispute"])
async def test_customer_is_not_shown_the_fraud_result(route: str) -> None:
    user = make_user(UserRole.customer)
    claim = make_claim()
    claim.fraud_flag, claim.fraud_score = True, Decimal("0.850")
    db = FakeSession(claim, Customer(id=claim.customer_id, user_id=user.id))

    if route == "get":
        result = await claims_api.get_claim(claim.id, user, db)
    else:
        result = await _dispute(claim, user, db)

    assert result["data"].fraud_flag is None
    assert result["data"].fraud_score is None
    assert claim_service.to_list_item(claim, user).fraud_flag is None
    # Only the response is blanked, never the stored claim.
    assert claim.fraud_flag is True
    assert claim.fraud_score == Decimal("0.850")


@pytest.mark.parametrize("role", [r for r in UserRole if r != UserRole.customer])
def test_staff_still_see_the_fraud_result(role: UserRole) -> None:
    claim = make_claim()
    claim.fraud_flag, claim.fraud_score = True, Decimal("0.850")
    staff = make_user(role)

    read = claim_service.to_read(claim, staff)

    assert (read.fraud_flag, read.fraud_score) == (True, Decimal("0.850"))
    assert claim_service.to_list_item(claim, staff).fraud_flag is True
