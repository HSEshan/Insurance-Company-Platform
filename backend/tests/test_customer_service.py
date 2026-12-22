"""``customer_service``: read model, create, list, profile lookup, update, deactivate.

Most tests run against ``MemoryDB``. ``list_customers`` joins ``users``, which
``MemoryDB`` doesn't evaluate, so it runs against a recorder and the SQL it
builds is checked by compiling it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.core.exceptions import ConflictError, NotFoundError
from app.core.security import decrypt_pii, verify_password
from app.models.audit import AuditLog
from app.models.customer import Customer
from app.models.enums import MfaMethod, RiskTier, UserRole
from app.models.user import User
from app.schemas.customer import CustomerCreate, CustomerUpdate
from app.services import customer_service
from tests.memory_db import MemoryDB
from tests.test_claim_access import make_user

T0 = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)


class CustomerDB(MemoryDB):
    """Stores ``user.customer`` along with the user, like the ORM cascade."""

    def add(self, obj: Any) -> None:
        super().add(obj)
        if isinstance(obj, User) and obj.customer is not None:
            obj.customer.user_id = obj.id
            obj.customer.user = obj
            self._store(obj.customer)


def make_customer(user: User | None = None, **fields: Any) -> Customer:
    customer = Customer(
        id=uuid.uuid4(),
        user_id=user.id if user else uuid.uuid4(),
        date_of_birth=date(1988, 5, 17),
        country="US",
        created_at=T0,
        **fields,
    )
    customer.user = user
    return customer


def _sql(statement: Any) -> str:
    return str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )


def new_customer(**overrides: Any) -> CustomerCreate:
    data: dict[str, Any] = {
        "email": "new.customer@example.com",
        "password": "Sup3rSecret!",
        "first_name": "New",
        "last_name": "Customer",
        "phone": "+15550001111",
        "date_of_birth": date(1990, 1, 1),
        "ssn": "123-45-6789",
        "dl_number": "D1234567",
        "dl_state": "TX",
        "city": "Austin",
        "state": "TX",
        "zip": "78701",
    }
    data.update(overrides)
    return CustomerCreate(**data)


# --------------------------------------------------------------------------- #
# to_read                                                                      #
# --------------------------------------------------------------------------- #
def test_read_model_masks_ssn_and_takes_names_from_the_user() -> None:
    user = make_user(UserRole.customer)
    user.phone = "+15551234567"
    customer = make_customer(
        user,
        ssn_last4="6789",
        ssn_encrypted="ciphertext",
        dl_number="D1",
        dl_state="TX",
        address_line1="1 Main St",
        city="Austin",
        state="TX",
        zip="78701",
        credit_score=712,
        risk_tier=RiskTier.preferred,
    )
    read = customer_service.to_read(customer)
    assert read.first_name == "Pat" and read.last_name == "Lee"
    assert read.email == user.email and read.phone == "+15551234567"
    assert read.ssn_masked == "***-**-6789"
    assert read.city == "Austin" and read.credit_score == 712
    assert read.risk_tier == RiskTier.preferred and read.created_at == T0
    dumped = read.model_dump()
    assert "ssn_encrypted" not in dumped and "ciphertext" not in repr(dumped)


def test_read_model_without_a_user_or_ssn() -> None:
    read = customer_service.to_read(make_customer(None))
    assert read.first_name is None and read.last_name is None
    assert read.email is None and read.phone is None
    assert read.ssn_masked is None


# --------------------------------------------------------------------------- #
# create_customer                                                              #
# --------------------------------------------------------------------------- #
async def test_create_customer_stores_a_customer_user_with_encrypted_ssn() -> None:
    agent = make_user(UserRole.agent)
    db = CustomerDB()

    customer = await customer_service.create_customer(db, new_customer(), actor=agent)

    (user,) = db.rows(User)
    assert customer.user is user and customer.user_id == user.id
    assert user.role == UserRole.customer and user.email == "new.customer@example.com"
    assert user.hashed_password != "Sup3rSecret!"
    assert verify_password("Sup3rSecret!", user.hashed_password)
    assert customer.ssn_last4 == "6789"
    assert customer.ssn_encrypted and "123456789" not in customer.ssn_encrypted
    assert decrypt_pii(customer.ssn_encrypted) == "123456789"
    assert customer.dl_number == "D1234567" and customer.dl_state == "TX"
    assert customer.city == "Austin"
    assert db.commits == 1

    [entry, account] = db.rows(AuditLog)
    assert account.entity_type == "user" and account.entity_id == user.id
    assert account.actor_id == agent.id and account.actor_role == agent.role
    assert account.new_value == {"role": "customer", "customer_id": str(customer.id)}
    assert entry.action == "customer.created" and entry.entity_id == customer.id
    assert entry.actor_id == agent.id
    assert entry.new_value == {"fields": sorted(new_customer().model_dump(exclude_unset=True))}


async def test_create_customer_without_ssn_stores_no_ssn() -> None:
    db = CustomerDB()
    customer = await customer_service.create_customer(db, new_customer(ssn=None))
    assert customer.ssn_last4 is None and customer.ssn_encrypted is None
    assert db.rows(AuditLog)[0].actor_id is None  # no actor: a system create


async def test_create_customer_refuses_a_taken_email() -> None:
    taken = make_user(UserRole.customer)
    taken.email = "new.customer@example.com"
    db = CustomerDB(taken)
    with pytest.raises(ConflictError) as exc:
        await customer_service.create_customer(db, new_customer())
    assert exc.value.code == "EMAIL_TAKEN"
    assert db.added == [] and db.commits == 0


def test_create_customer_schema_normalises_and_checks_the_ssn() -> None:
    assert new_customer(ssn=" 123-45-6789 ").ssn == "123456789"
    with pytest.raises(ValidationError):
        new_customer(ssn="12-345")


def test_staff_created_customer_email_must_be_an_email() -> None:
    with pytest.raises(ValidationError):
        new_customer(email="not-an-email")


async def test_create_customer_stores_the_email_as_a_plain_string() -> None:
    db = CustomerDB()
    await customer_service.create_customer(db, new_customer())
    user = db.rows(User)[0]
    assert type(user.email) is str and user.email == "new.customer@example.com"


# --------------------------------------------------------------------------- #
# list_customers                                                               #
# --------------------------------------------------------------------------- #
class ListDB:
    def __init__(self, rows: list[Customer], total: int | None) -> None:
        self.rows = rows
        self.total = total
        self.statements: list[Any] = []

    async def scalar(self, stmt: Any) -> Any:
        self.statements.append(stmt)
        return self.total

    async def scalars(self, stmt: Any) -> Any:
        self.statements.append(stmt)
        rows = self.rows

        class _R:
            def all(self) -> list[Customer]:
                return rows

        return _R()


async def test_list_customers_pages_newest_first_without_search() -> None:
    rows = [make_customer(make_user(UserRole.customer))]
    db = ListDB(rows, 41)
    found, total = await customer_service.list_customers(db, page=3, per_page=20, search=None)
    assert found == rows and total == 41
    count_sql, list_sql = (_sql(s) for s in db.statements)
    assert "count(customers.id)" in count_sql and "JOIN users" in count_sql
    assert "LIKE" not in count_sql and "LIKE" not in list_sql
    assert "ORDER BY customers.created_at DESC" in list_sql
    assert "LIMIT 20 OFFSET 40" in list_sql


async def test_list_customers_search_filters_rows_and_count_literally() -> None:
    db = ListDB([], None)
    found, total = await customer_service.list_customers(
        db, page=1, per_page=10, search="Ann_50%"
    )
    assert found == [] and total == 0  # a NULL count reads as 0
    assert len(db.statements) == 2
    for stmt in db.statements:
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        for column in ("users.first_name", "users.last_name", "users.email"):
            assert f"lower({column}) LIKE" in sql, sql
        assert sql.count("ESCAPE") == 3
        patterns = [v for v in compiled.params.values() if isinstance(v, str)]
        # Lower-cased, with ``_`` and ``%`` escaped so they match literally.
        assert patterns == ["%ann\\_50\\%%"] * 3


async def test_empty_search_string_is_no_filter() -> None:
    db = ListDB([], 0)
    await customer_service.list_customers(db, page=1, per_page=10, search="")
    assert all("LIKE" not in _sql(s) for s in db.statements)


# --------------------------------------------------------------------------- #
# get_customer / get_customer_by_user                                          #
# --------------------------------------------------------------------------- #
async def test_get_customer_by_id_and_unknown_id() -> None:
    customer = make_customer(make_user(UserRole.customer))
    db = MemoryDB(customer)
    assert await customer_service.get_customer(db, customer.id) is customer
    with pytest.raises(NotFoundError) as exc:
        await customer_service.get_customer(db, uuid.uuid4())
    assert exc.value.code == "CUSTOMER_NOT_FOUND"


async def test_get_customer_by_user_finds_the_profile() -> None:
    user = make_user(UserRole.customer)
    customer = make_customer(user)
    db = MemoryDB(make_customer(make_user(UserRole.customer)), customer)
    assert await customer_service.get_customer_by_user(db, user.id) is customer


async def test_get_customer_by_user_without_a_profile_is_404() -> None:
    with pytest.raises(NotFoundError) as exc:
        await customer_service.get_customer_by_user(MemoryDB(), uuid.uuid4())
    assert exc.value.code == "CUSTOMER_NOT_FOUND"
    assert exc.value.message == "Customer profile not found."


# --------------------------------------------------------------------------- #
# update_customer                                                              #
# --------------------------------------------------------------------------- #
async def test_phone_change_resets_verification_and_is_audited() -> None:
    user = make_user(UserRole.customer)
    user.phone = "+15551234567"
    user.phone_verified_at = T0
    customer = make_customer(user, city="Austin")
    db = MemoryDB(customer)

    updated = await customer_service.update_customer(
        db, customer.id, CustomerUpdate(phone="+15559876543"), actor=user
    )

    assert updated is customer
    assert user.phone == "+15559876543" and user.phone_verified_at is None
    (entry,) = db.rows(AuditLog)
    assert entry.action == "customer.updated" and entry.new_value == {"fields": ["phone"]}
    assert "+1555" not in repr(entry.new_value)


async def test_only_explicit_null_clears_phone() -> None:
    user = make_user(UserRole.customer)
    user.phone = "+15551234567"
    user.phone_verified_at = T0
    customer = make_customer(user)
    db = MemoryDB(customer)

    await customer_service.update_customer(db, customer.id, CustomerUpdate())
    assert user.phone == "+15551234567" and user.phone_verified_at == T0
    await customer_service.update_customer(db, customer.id, CustomerUpdate(phone=None))
    assert user.phone is None and user.phone_verified_at is None
    (entry,) = db.rows(AuditLog)
    assert entry.new_value == {"fields": ["phone"]}


@pytest.mark.parametrize("phone", ["+15559876543", None])
async def test_phone_used_for_sms_mfa_cannot_be_changed(phone: str | None) -> None:
    user = make_user(UserRole.customer)
    user.phone = "+15551234567"
    user.mfa_method = MfaMethod.sms
    customer = make_customer(user)
    db = MemoryDB(customer)
    with pytest.raises(ConflictError) as exc:
        await customer_service.update_customer(
            db, customer.id, CustomerUpdate(phone=phone)
        )
    assert exc.value.code == "PHONE_USED_FOR_MFA"
    assert user.phone == "+15551234567" and db.commits == 0


async def test_phone_on_a_customer_without_a_user_is_ignored() -> None:
    customer = make_customer(None)
    db = MemoryDB(customer)
    await customer_service.update_customer(
        db, customer.id, CustomerUpdate(phone="+15559876543", city="Dallas")
    )
    assert customer.city == "Dallas"
    (entry,) = db.rows(AuditLog)
    assert entry.new_value == {"fields": ["city"]}


async def test_update_unknown_customer_is_404() -> None:
    db = MemoryDB()
    with pytest.raises(NotFoundError):
        await customer_service.update_customer(db, uuid.uuid4(), CustomerUpdate(city="X"))
    assert db.commits == 0


# --------------------------------------------------------------------------- #
# deactivate_customer                                                          #
# --------------------------------------------------------------------------- #
async def test_deactivate_turns_off_the_login() -> None:
    user = make_user(UserRole.customer)
    customer = make_customer(user)
    db = MemoryDB(customer)
    await customer_service.deactivate_customer(db, customer.id)
    assert user.is_active is False and db.commits == 1


async def test_deactivate_customer_without_a_user_still_commits() -> None:
    customer = make_customer(None)
    db = MemoryDB(customer)
    await customer_service.deactivate_customer(db, customer.id)
    assert db.commits == 1


async def test_deactivate_unknown_customer_is_404() -> None:
    db = MemoryDB()
    with pytest.raises(NotFoundError):
        await customer_service.deactivate_customer(db, uuid.uuid4())
    assert db.commits == 0


async def test_deactivating_a_customer_is_audited() -> None:
    user = make_user(UserRole.customer)
    customer = make_customer(user)
    manager = make_user(UserRole.manager)
    db = MemoryDB(customer)
    await customer_service.deactivate_customer(db, customer.id, actor=manager)
    (entry,) = db.rows(AuditLog)
    assert entry.action == "customer.deactivated"
    assert entry.entity_type == "customer" and entry.entity_id == customer.id
    assert entry.actor_id == manager.id
    assert entry.old_value == {"is_active": True}
    assert entry.new_value == {"is_active": False}
    assert db.commits == 1
