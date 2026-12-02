"""Adjusters see policies, and policy/customer documents, only through their claims.

specs.md §4 gives adjusters no policy or customer visibility of their own ("View
own policies" and "View all customers" are blank for Adjuster) and §10
"Authorization" limits them to claims assigned to them. These tests pin every
policy-by-id and policy/customer-document route to "has a claim assigned to me".
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.api.v1.endpoints import documents as documents_api
from app.api.v1.endpoints import policies as policies_api
from app.core.exceptions import ForbiddenError
from app.models.claim import Claim
from app.models.customer import Customer
from app.models.document import Document
from app.models.enums import (
    DocumentOwnerType,
    DocumentType,
    PaymentFrequency,
    PolicyStatus,
    PolicyType,
    UserRole,
)
from app.models.policy import Policy
from app.models.user import User
from app.schemas.document import DocumentPresignRequest
from app.services import document_service, policy_service


class _Rows:
    def all(self) -> list[object]:
        return []


class FakeSession:
    """Answers each ``scalar`` by what it selects.

    ``assigned`` is whether the adjuster-has-a-claim lookup finds a row. Every
    statement is kept so tests can check the filters the services built.
    """

    def __init__(
        self,
        *,
        policy: Policy | None = None,
        customer: Customer | None = None,
        document: Document | None = None,
        assigned: bool = False,
        count: int = 0,
    ) -> None:
        self.policy = policy
        self.customer = customer
        self.document = document
        self.assigned = assigned
        self.count = count
        self.statements: list[Any] = []
        self.commits = 0

    async def scalar(self, statement: Any) -> object:
        self.statements.append(statement)
        desc = statement.column_descriptions[0]
        entity, name = desc.get("entity"), desc.get("name")
        if entity is Claim and name == "id":
            return uuid.uuid4() if self.assigned else None
        if entity is Policy and name == "Policy":
            return self.policy
        if entity is Customer:
            return self.customer
        if entity is Document:
            return self.document
        if name == "count":
            return self.count
        return None

    async def scalars(self, statement: Any) -> _Rows:
        self.statements.append(statement)
        return _Rows()

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, _obj: object) -> None:
        return None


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


def make_policy() -> Policy:
    now = datetime.now(UTC)
    return Policy(
        id=uuid.uuid4(),
        policy_number="AUTO-2026-000001",
        customer_id=uuid.uuid4(),
        policy_type=PolicyType.auto,
        status=PolicyStatus.active,
        effective_date=date(2026, 1, 1),
        expiration_date=date(2027, 1, 1),
        annual_premium=Decimal("1200.00"),
        payment_frequency=PaymentFrequency.monthly,
        created_at=now,
        updated_at=now,
    )


def make_customer() -> Customer:
    return Customer(id=uuid.uuid4(), user_id=uuid.uuid4(), date_of_birth=date(1990, 1, 1))


def make_document(owner_type: DocumentOwnerType, owner_id: uuid.UUID) -> Document:
    return Document(
        id=uuid.uuid4(),
        owner_type=owner_type,
        owner_id=owner_id,
        document_type=DocumentType.other,
        file_name="file.pdf",
        storage_bucket=document_service.bucket_for(owner_type),
        storage_key=f"{owner_type.value}/{owner_id}/file.pdf",
        is_verified=False,
        created_at=datetime.now(UTC),
    )


@pytest.fixture(autouse=True)
def _stub_storage_and_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        document_service.storage, "presigned_get_url", lambda *a, **k: "https://get"
    )
    monkeypatch.setattr(
        document_service.storage, "presigned_put_url", lambda *a, **k: "https://put"
    )

    async def _no_audit(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(document_service.audit_service, "record", _no_audit)

    async def _to_read(_db: object, policy: Policy) -> dict[str, str]:
        return {"id": str(policy.id)}

    monkeypatch.setattr(policy_service, "to_read", _to_read)


Route = Callable[[User, FakeSession], Awaitable[Any]]


def _policy_routes(policy: Policy) -> dict[str, Route]:
    doc = make_document(DocumentOwnerType.policy, policy.id)
    return {
        "GET /policies/{id}": lambda u, db: policies_api.get_policy(policy.id, u, db),
        "GET /policies/{id}/endorsements": lambda u, db: policies_api.list_endorsements(
            policy.id, u, db
        ),
        "GET /policies/{id}/documents": lambda u, db: policies_api.list_policy_documents(
            policy.id, u, db
        ),
        "GET /documents?owner_type=policy": lambda u, db: documents_api.list_documents(
            DocumentOwnerType.policy, policy.id, None, u, db
        ),
        "GET /documents/{id}/download (policy)": lambda u, db: (
            documents_api.download_document(doc.id, u, _with_doc(db, doc))
        ),
        "POST /documents/{id}/verify (policy)": lambda u, db: (
            documents_api.verify_document(doc.id, u, _with_doc(db, doc))
        ),
        "POST /documents/presign-upload (policy)": lambda u, db: (
            document_service.presign_upload(
                db,
                u,
                DocumentPresignRequest(
                    owner_type=DocumentOwnerType.policy,
                    owner_id=policy.id,
                    document_type=DocumentType.other,
                    file_name="a.pdf",
                    mime_type="application/pdf",
                    file_size_bytes=10,
                ),
            )
        ),
    }


def _customer_routes(customer: Customer) -> dict[str, Route]:
    doc = make_document(DocumentOwnerType.customer, customer.id)
    return {
        "GET /documents?owner_type=customer": lambda u, db: documents_api.list_documents(
            DocumentOwnerType.customer, customer.id, None, u, db
        ),
        "GET /documents/{id}/download (customer)": lambda u, db: (
            documents_api.download_document(doc.id, u, _with_doc(db, doc))
        ),
        "POST /documents/{id}/verify (customer)": lambda u, db: (
            documents_api.verify_document(doc.id, u, _with_doc(db, doc))
        ),
    }


def _with_doc(db: FakeSession, doc: Document) -> FakeSession:
    db.document = doc
    return db


_POLICY_ROUTE_NAMES = sorted(_policy_routes(make_policy()))
_CUSTOMER_ROUTE_NAMES = sorted(_customer_routes(make_customer()))


@pytest.mark.parametrize("route", _POLICY_ROUTE_NAMES)
async def test_adjuster_without_a_claim_on_the_policy_is_forbidden(route: str) -> None:
    policy = make_policy()
    db = FakeSession(policy=policy, assigned=False)
    with pytest.raises(ForbiddenError):
        await _policy_routes(policy)[route](make_user(UserRole.adjuster), db)


@pytest.mark.parametrize("route", _POLICY_ROUTE_NAMES)
async def test_adjuster_with_an_assigned_claim_on_the_policy_is_allowed(route: str) -> None:
    policy = make_policy()
    db = FakeSession(policy=policy, assigned=True)
    await _policy_routes(policy)[route](make_user(UserRole.adjuster), db)


@pytest.mark.parametrize("route", _CUSTOMER_ROUTE_NAMES)
async def test_adjuster_without_a_claim_for_the_customer_is_forbidden(route: str) -> None:
    customer = make_customer()
    db = FakeSession(customer=customer, assigned=False)
    with pytest.raises(ForbiddenError):
        await _customer_routes(customer)[route](make_user(UserRole.adjuster), db)


@pytest.mark.parametrize("route", _CUSTOMER_ROUTE_NAMES)
async def test_adjuster_with_an_assigned_claim_for_the_customer_is_allowed(
    route: str,
) -> None:
    customer = make_customer()
    db = FakeSession(customer=customer, assigned=True)
    await _customer_routes(customer)[route](make_user(UserRole.adjuster), db)


@pytest.mark.parametrize("role", [UserRole.agent, UserRole.manager, UserRole.super_admin])
@pytest.mark.parametrize("route", _POLICY_ROUTE_NAMES)
async def test_other_staff_still_reach_any_policy(role: UserRole, route: str) -> None:
    policy = make_policy()
    db = FakeSession(policy=policy, assigned=False)
    await _policy_routes(policy)[route](make_user(role), db)


@pytest.mark.parametrize("role", [UserRole.agent, UserRole.manager, UserRole.super_admin])
@pytest.mark.parametrize("route", _CUSTOMER_ROUTE_NAMES)
async def test_other_staff_still_reach_any_customer_documents(
    role: UserRole, route: str
) -> None:
    customer = make_customer()
    db = FakeSession(customer=customer, assigned=False)
    await _customer_routes(customer)[route](make_user(role), db)


async def test_policy_payments_route_is_scoped_before_the_payment_check() -> None:
    policy = make_policy()
    db = FakeSession(policy=policy, assigned=False)
    with pytest.raises(ForbiddenError, match="policy"):
        await policies_api.list_policy_payments(policy.id, make_user(UserRole.adjuster), db)


def _sql(statement: Any) -> str:
    return str(
        statement.compile(
            dialect=postgresql.dialect(),  # type: ignore[no-untyped-call]
            compile_kwargs={"literal_binds": True},
        )
    )


async def test_assigned_claim_lookup_filters_on_adjuster_and_policy() -> None:
    adjuster, policy = make_user(UserRole.adjuster), make_policy()
    db = FakeSession(policy=policy, assigned=True)
    await policy_service.assert_policy_access(db, policy, adjuster)  # type: ignore[arg-type]
    sql = _sql(db.statements[-1])
    assert f"claims.adjuster_id = '{adjuster.id}'" in sql
    assert f"claims.policy_id = '{policy.id}'" in sql


async def test_assigned_claim_lookup_filters_on_adjuster_and_customer() -> None:
    adjuster, customer = make_user(UserRole.adjuster), make_customer()
    db = FakeSession(customer=customer, assigned=True)
    await document_service.assert_owner_access(
        db,  # type: ignore[arg-type]
        DocumentOwnerType.customer,
        customer.id,
        adjuster,
    )
    sql = _sql(db.statements[-1])
    assert f"claims.adjuster_id = '{adjuster.id}'" in sql
    assert f"claims.customer_id = '{customer.id}'" in sql


async def test_policy_list_is_limited_to_policies_with_assigned_claims() -> None:
    adjuster = make_user(UserRole.adjuster)
    db = FakeSession()
    await policy_service.list_policies(db, adjuster, page=1, per_page=20)  # type: ignore[arg-type]
    for statement in db.statements:
        sql = _sql(statement)
        assert "policies.id IN (SELECT claims.policy_id" in sql
        assert f"claims.adjuster_id = '{adjuster.id}'" in sql


@pytest.mark.parametrize("role", [UserRole.agent, UserRole.manager])
async def test_policy_list_is_unscoped_for_agents_and_managers(role: UserRole) -> None:
    db = FakeSession()
    await policy_service.list_policies(db, make_user(role), page=1, per_page=20)  # type: ignore[arg-type]
    assert all("claims" not in _sql(s) for s in db.statements)


async def test_adjuster_policy_list_still_honours_customer_filter() -> None:
    adjuster, customer_id = make_user(UserRole.adjuster), uuid.uuid4()
    db = FakeSession()
    await policy_service.list_policies(
        db,  # type: ignore[arg-type]
        adjuster,
        page=1,
        per_page=20,
        customer_id=customer_id,
    )
    sql = _sql(db.statements[-1])
    assert "claims.adjuster_id" in sql
    assert f"policies.customer_id = '{customer_id}'" in sql


async def test_quote_documents_stay_closed_to_adjusters() -> None:
    # Quote attachments are underwriting evidence; adjusters were already excluded.
    from app.models.quote import Quote
    from app.services import quote_service

    quote = Quote(id=uuid.uuid4(), customer_id=uuid.uuid4())
    with pytest.raises(ForbiddenError):
        await quote_service.assert_quote_access(
            FakeSession(assigned=True),  # type: ignore[arg-type]
            quote,
            make_user(UserRole.adjuster),
        )
