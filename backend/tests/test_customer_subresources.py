"""``GET /customers/{id}/policies|claims|payments|documents|audit`` authorization.

The routes run through FastAPI with the auth and DB dependencies overridden, and
the list services replaced by recorders, so these check the role gates and the
customer-ownership rule without a database. The SQL scoping the services add is
checked separately by compiling the statements they build.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from app.api.deps import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.customer import Customer
from app.models.enums import UserRole
from app.services import (
    audit_service,
    claim_service,
    customer_service,
    document_service,
    payment_service,
    policy_service,
)
from tests.test_mfa import make_user

PREFIX = "/api/v1/customers"
LISTS = ("policies", "claims", "payments", "documents")
AGENT_AND_UP = (UserRole.agent, UserRole.manager, UserRole.super_admin)


class FakeSession:
    """Answers customer lookups with one customer (or None), counts with 0."""

    def __init__(self, customer: Customer | None) -> None:
        self.customer = customer
        self.statements: list[Any] = []

    async def scalar(self, statement):
        self.statements.append(statement)
        if statement.column_descriptions[0]["entity"] is Customer:
            return self.customer
        return 0

    async def scalars(self, statement):
        self.statements.append(statement)
        return _Rows()

    async def execute(self, statement):
        self.statements.append(statement)
        return []


class _Rows:
    def all(self) -> list:
        return []


def _sql(statement) -> str:
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


@pytest.fixture
def calls(monkeypatch) -> dict[str, dict]:
    """Replace each list service with a recorder of its keyword arguments."""
    recorded: dict[str, dict] = {}

    def recorder(name: str):
        async def _fake(db, *args, **kwargs):
            recorded[name] = {"args": args, **kwargs}
            return [], 0

        return _fake

    monkeypatch.setattr(policy_service, "list_policies", recorder("policies"))
    monkeypatch.setattr(claim_service, "list_claims", recorder("claims"))
    monkeypatch.setattr(payment_service, "list_payments", recorder("payments"))
    monkeypatch.setattr(
        document_service, "list_customer_documents", recorder("documents")
    )
    monkeypatch.setattr(audit_service, "list_logs", recorder("audit"))
    return recorded


@pytest.fixture
def client():
    yield TestClient(app)
    app.dependency_overrides.clear()


def _as(user, customer: Customer | None) -> None:
    async def _db():
        yield FakeSession(customer)

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = _db


def _customer(user_id: uuid.UUID | None = None) -> Customer:
    return Customer(id=uuid.uuid4(), user_id=user_id or uuid.uuid4())


# --------------------------------------------------------------------------- #
# Customers: own records only                                                  #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("resource", LISTS)
def test_customer_reads_own_sub_resources(client, calls, resource) -> None:
    user = make_user(role=UserRole.customer)
    own = _customer(user.id)
    _as(user, own)

    response = client.get(f"{PREFIX}/{own.id}/{resource}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True and body["data"] == []
    assert body["meta"]["total"] == 0
    recorded = calls[resource]
    passed = recorded.get("customer_id") or recorded["args"][-1]
    assert passed == own.id


@pytest.mark.parametrize("resource", (*LISTS, "audit"))
def test_customer_cannot_read_another_customer(client, calls, resource) -> None:
    user = make_user(role=UserRole.customer)
    own = _customer(user.id)
    _as(user, own)

    response = client.get(f"{PREFIX}/{uuid.uuid4()}/{resource}")

    assert response.status_code == 403
    assert response.json()["success"] is False
    assert calls == {}


def test_customer_without_profile_is_forbidden(client, calls) -> None:
    _as(make_user(role=UserRole.customer), None)

    response = client.get(f"{PREFIX}/{uuid.uuid4()}/policies")

    assert response.status_code == 403
    assert calls == {}


def test_customer_cannot_read_own_audit_history(client, calls) -> None:
    user = make_user(role=UserRole.customer)
    own = _customer(user.id)
    _as(user, own)

    assert client.get(f"{PREFIX}/{own.id}/audit").status_code == 403
    assert calls == {}


# --------------------------------------------------------------------------- #
# Staff                                                                        #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("role", AGENT_AND_UP)
@pytest.mark.parametrize("resource", ("policies", "claims", "documents"))
def test_staff_read_customer_lists(client, calls, role, resource) -> None:
    target = _customer()
    user = make_user(role=role)
    _as(user, target)

    response = client.get(f"{PREFIX}/{target.id}/{resource}")

    assert response.status_code == 200, response.text
    # The caller is passed through, so module rules still apply in the service.
    assert calls[resource]["args"][0] is user


@pytest.mark.parametrize("resource", (*LISTS, "audit"))
@pytest.mark.parametrize("exists", [True, False])
def test_adjuster_is_forbidden_on_customer_sub_resources(
    client, calls, resource, exists
) -> None:
    # Spec min role is Agent. Adjusters would otherwise see quote document
    # metadata and could tell real customer ids (200) from unknown ones (404).
    target = _customer()
    _as(make_user(role=UserRole.adjuster), target if exists else None)

    response = client.get(f"{PREFIX}/{target.id}/{resource}")

    assert response.status_code == 403
    assert calls == {}


@pytest.mark.parametrize("resource", ["customers", "notifications", "audit"])
def test_page_offset_must_fit_postgres_bigint(client, calls, resource) -> None:
    _as(make_user(role=UserRole.manager), _customer())
    response = client.get(f"/api/v1/{resource}", params={"page": 2**62, "per_page": 20})
    assert response.status_code == 422
    assert calls == {}


@pytest.mark.parametrize("resource", (*LISTS, "audit"))
def test_page_is_bounded(client, calls, resource) -> None:
    target = _customer()
    _as(make_user(role=UserRole.manager), target)

    response = client.get(f"{PREFIX}/{target.id}/{resource}", params={"page": 10_001})

    assert response.status_code == 422
    assert calls == {}


@pytest.mark.parametrize(
    "path", ["{prefix}/{id}/audit", "/api/v1/audit", "/api/v1/audit/export"]
)
def test_audit_action_filter_is_bounded(client, calls, monkeypatch, path) -> None:
    exported: list = []
    monkeypatch.setattr(audit_service, "export_csv", lambda *a, **k: exported.append(1))
    target = _customer()
    _as(make_user(role=UserRole.manager), target)
    url = path.format(prefix=PREFIX, id=target.id)

    response = client.get(url, params={"action": "a" * 101})

    assert response.status_code == 422
    assert calls == {} and exported == []


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        (UserRole.agent, 200),
        (UserRole.manager, 200),
        (UserRole.super_admin, 200),
        (UserRole.adjuster, 403),
    ],
)
def test_payment_history_roles(client, calls, role, expected) -> None:
    target = _customer()
    _as(make_user(role=role), target)

    response = client.get(f"{PREFIX}/{target.id}/payments")

    assert response.status_code == expected
    assert ("payments" in calls) is (expected == 200)


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        (UserRole.manager, 200),
        (UserRole.super_admin, 200),
        (UserRole.agent, 403),
        (UserRole.adjuster, 403),
    ],
)
def test_audit_history_is_manager_and_up(client, calls, role, expected) -> None:
    target = _customer()
    _as(make_user(role=role), target)

    response = client.get(f"{PREFIX}/{target.id}/audit")

    assert response.status_code == expected
    if expected == 200:
        assert calls["audit"]["scope"] is not None


@pytest.mark.parametrize("resource", (*LISTS, "audit"))
def test_unknown_customer_is_404_for_staff(client, calls, resource) -> None:
    _as(make_user(role=UserRole.manager), None)

    response = client.get(f"{PREFIX}/{uuid.uuid4()}/{resource}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "CUSTOMER_NOT_FOUND"
    assert calls == {}


@pytest.mark.parametrize("resource", (*LISTS, "audit"))
def test_anonymous_request_is_rejected(client, resource) -> None:
    response = client.get(f"{PREFIX}/{uuid.uuid4()}/{resource}")
    assert response.status_code == 401


# --------------------------------------------------------------------------- #
# SQL scoping inside the reused services                                       #
# --------------------------------------------------------------------------- #
async def test_adjuster_claims_stay_scoped_to_assignments() -> None:
    adjuster = make_user(role=UserRole.adjuster)
    customer_id = uuid.uuid4()
    db = FakeSession(None)

    await claim_service.list_claims(
        db, adjuster, page=1, per_page=20, customer_id=customer_id
    )

    listing = _sql(db.statements[-1])
    assert f"claims.adjuster_id = '{adjuster.id}'" in listing
    assert f"claims.customer_id = '{customer_id}'" in listing


async def test_customer_payments_never_widen_past_own_ledger() -> None:
    user = make_user(role=UserRole.customer)
    own = _customer(user.id)
    other_id = uuid.uuid4()
    db = FakeSession(own)

    await payment_service.list_payments(db, user, customer_id=other_id)

    listing = _sql(db.statements[-1])
    assert f"payments.customer_id = '{own.id}'" in listing
    assert f"payments.customer_id = '{other_id}'" in listing


def test_customer_documents_cover_every_owner_type() -> None:
    customer_id = uuid.uuid4()
    condition = _sql(document_service.customer_documents_condition(customer_id))

    for owner in ("customer", "quote", "policy", "claim"):
        assert f"documents.owner_type = '{owner}'" in condition
    assert f"'{customer_id}'" in condition


def test_customer_audit_scope_includes_user_and_owned_records() -> None:
    customer = _customer()
    scope = _sql(customer_service.customer_audit_scope(customer))

    assert f"audit_logs.entity_id = '{customer.user_id}'" in scope
    for entity in (
        "user",
        "customer",
        "quote",
        "policy",
        "endorsement",
        "premium_schedule",
        "claim",
        "payment",
        "document",
    ):
        assert f"audit_logs.entity_type = '{entity}'" in scope


class _AuditSession:
    """Accepts the writes ``create_customer``/``update_customer`` make."""

    def __init__(self) -> None:
        self.added: list[Any] = []

    async def scalar(self, statement):
        return None

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if getattr(obj, "customer", None) is not None and obj.customer.id is None:
                obj.customer.id = uuid.uuid4()

    async def commit(self) -> None:
        return None


async def test_customer_create_and_update_are_audited_without_values(
    monkeypatch,
) -> None:
    from app.schemas.customer import CustomerCreate, CustomerUpdate

    recorded: list[dict] = []

    async def _record(db, **kwargs):
        recorded.append(kwargs)

    existing = _customer()

    async def _get(db, customer_id):
        return existing

    monkeypatch.setattr(audit_service, "record", _record)
    monkeypatch.setattr(customer_service, "get_customer", _get)
    agent = make_user(role=UserRole.agent)
    db = _AuditSession()

    await customer_service.create_customer(
        db,
        CustomerCreate(
            email="new.customer@example.com",
            password="Sup3rSecret!",
            first_name="New",
            last_name="Customer",
            date_of_birth=date(1990, 1, 1),
            ssn="123456789",
        ),
        actor=agent,
    )
    await customer_service.update_customer(
        db, existing.id, CustomerUpdate(city="Springfield"), actor=agent
    )

    created, account, updated = recorded
    assert account["entity_type"] == "user"
    assert created["action"] == "customer.created"
    assert created["entity_type"] == "customer" and created["actor"] is agent
    assert "ssn" in created["new_value"]["fields"]
    assert "123456789" not in repr(created) and "Sup3rSecret!" not in repr(created)
    assert updated == {
        "action": "customer.updated",
        "entity_type": "customer",
        "entity_id": existing.id,
        "actor": agent,
        "new_value": {"fields": ["city"]},
    }


async def test_customer_update_audits_only_changed_fields(monkeypatch) -> None:
    """Resending unchanged values must not read as a phone/address change."""
    from app.schemas.customer import CustomerUpdate

    recorded: list[dict] = []

    async def _record(db, **kwargs):
        recorded.append(kwargs)

    user = make_user(role=UserRole.customer)
    user.phone = "+15551234567"
    existing = _customer(user.id)
    existing.user = user
    existing.city = "Springfield"
    existing.zip = "62701"

    async def _get(db, customer_id):
        return existing

    monkeypatch.setattr(audit_service, "record", _record)
    monkeypatch.setattr(customer_service, "get_customer", _get)
    db = _AuditSession()

    # Same phone, same city, new zip: only ``zip`` is audited.
    await customer_service.update_customer(
        db,
        existing.id,
        CustomerUpdate(phone="+15551234567", city="Springfield", zip="62702"),
        actor=user,
    )
    # Nothing changed: no audit row.
    await customer_service.update_customer(
        db, existing.id, CustomerUpdate(city="Springfield"), actor=user
    )

    (updated,) = recorded
    assert updated["new_value"] == {"fields": ["zip"]}


def test_audit_scope_limits_notes_to_owned_claims() -> None:
    customer = _customer()
    scope = _sql(customer_service.customer_audit_scope(customer))
    assert "audit_logs.entity_type = 'claim_note'" in scope
    assert "claim_notes.claim_id IN (SELECT claims.id" in scope
    assert f"claims.customer_id = '{customer.id}'" in scope


def test_audit_scope_checks_deleted_document_owners() -> None:
    customer = _customer()
    scope = _sql(customer_service.customer_audit_scope(customer))
    for snapshot in ("old_value", "new_value"):
        for field in ("owner_type", "owner_id"):
            assert f"audit_logs.{snapshot} ->> '{field}'" in scope
    assert "NOT (EXISTS" in scope
    assert f"= '{customer.id}'" in scope


def test_nul_input_in_search(client) -> None:
    _as(make_user(role=UserRole.manager), None)
    response = client.get(PREFIX, params={"search": "a\x00b"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_nul_input_in_body(client) -> None:
    _as(make_user(role=UserRole.manager), None)
    response = client.patch(f"{PREFIX}/{uuid.uuid4()}", json={"phone": "1\x002"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_missing_policy_history_customer(client) -> None:
    _as(make_user(role=UserRole.agent), None)
    response = client.get(
        "/api/v1/reports/customer-policy-history", params={"customer_id": str(uuid.uuid4())}
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "CUSTOMER_NOT_FOUND"
