"""Quote endpoints over HTTP: role gates and envelope wiring (specs.md API table).

The authenticated user is injected with a dependency override and the
database is a ``MemoryDB``, so each request runs the real router, role gate
and service code.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.models.customer import Customer
from app.models.enums import PolicyType, QuoteStatus, RiskTier, UserRole
from app.models.quote import Quote
from app.models.user import User
from app.services import notification_service
from tests.memory_db import MemoryDB
from tests.test_claim_access import make_user

PREFIX = f"{settings.API_V1_PREFIX}/quotes"
TODAY = datetime.now(UTC).date()

AUTO = {"state": "OH", "driver_age": 40, "vehicle_year": 2018}
HOME = {"state": "OH", "dwelling_coverage": "300000", "year_built": 2010, "roof_year": 2015}
LIFE = {"age": 35, "coverage_amount": "500000"}


class Harness:
    def __init__(self) -> None:
        self.db = MemoryDB()
        self.user: User = make_user(UserRole.agent)

    def as_(self, role: UserRole) -> User:
        self.user = make_user(role)
        return self.user


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    harness = Harness()

    async def _db():
        yield harness.db

    async def _notify(*_a, **_k):
        return None

    monkeypatch.setattr(notification_service, "notify_customer", _notify)
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: harness.user
    yield harness
    app.dependency_overrides.clear()


@pytest.fixture
def client(h: Harness) -> TestClient:
    return TestClient(app)


def seed_quote(h: Harness, status: QuoteStatus, customer_id: uuid.UUID | None = None) -> Quote:
    quote = Quote(
        id=uuid.uuid4(),
        customer_id=customer_id or uuid.uuid4(),
        policy_type=PolicyType.auto,
        status=status,
        quoted_premium=Decimal("1200.00"),
        monthly_premium=Decimal("100.00"),
        risk_tier=RiskTier.standard,
        rating_inputs=AUTO,
        policy_details={"vin": "1HGCM82633A004352"},
        effective_date=TODAY,
        expiry_date=TODAY + timedelta(days=20),
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    h.db.add(quote)
    return quote


# --------------------------------------------------------------------------- #
# rating previews                                                              #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(("lob", "body"), [("auto", AUTO), ("home", HOME), ("life", LIFE)])
def test_rate_preview_prices_without_saving(
    client: TestClient, h: Harness, lob: str, body: dict
) -> None:
    h.as_(UserRole.customer)
    res = client.post(f"{PREFIX}/rate/{lob}", json=body)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert Decimal(data["annual_premium"]) > 0 and data["factors"]
    assert h.db.added == []


@pytest.mark.parametrize("role", [UserRole.adjuster, UserRole.manager])
def test_rate_preview_is_for_quoters_only(
    client: TestClient, h: Harness, role: UserRole
) -> None:
    h.as_(role)
    res = client.post(f"{PREFIX}/rate/auto", json=AUTO)
    assert res.status_code == 403
    assert res.json()["success"] is False


# --------------------------------------------------------------------------- #
# persisted quotes                                                             #
# --------------------------------------------------------------------------- #
def test_customer_creates_and_reads_own_quote(client: TestClient, h: Harness) -> None:
    user = h.as_(UserRole.customer)
    cust = Customer(id=uuid.uuid4(), user_id=user.id, date_of_birth=date(1990, 1, 1))
    h.db.add(cust)
    res = client.post(
        PREFIX,
        json={
            "policy_type": "auto",
            "effective_date": TODAY.isoformat(),
            "auto_rating": AUTO,
            "auto_details": {"vin": "1HGCM82633A004352"},
        },
    )
    assert res.status_code == 201, res.text
    quote = res.json()["data"]
    assert quote["status"] == "draft" and quote["customer_id"] == str(cust.id)

    got = client.get(f"{PREFIX}/{quote['id']}")
    assert got.status_code == 200 and got.json()["data"]["id"] == quote["id"]

    listed = client.get(PREFIX)
    body = listed.json()
    assert listed.status_code == 200 and body["meta"]["total"] == 1
    assert body["data"][0]["id"] == quote["id"]


def test_create_without_lob_block_is_422(client: TestClient, h: Harness) -> None:
    h.as_(UserRole.agent)
    res = client.post(
        PREFIX, json={"policy_type": "home", "effective_date": TODAY.isoformat()}
    )
    assert res.status_code == 422 and res.json()["success"] is False


def test_customer_cannot_read_someone_elses_quote(client: TestClient, h: Harness) -> None:
    user = h.as_(UserRole.customer)
    h.db.add(Customer(id=uuid.uuid4(), user_id=user.id, date_of_birth=date(1990, 1, 1)))
    quote = seed_quote(h, QuoteStatus.approved)
    assert client.get(f"{PREFIX}/{quote.id}").status_code == 403


def test_adjuster_cannot_list_quotes(client: TestClient, h: Harness) -> None:
    h.as_(UserRole.adjuster)
    assert client.get(PREFIX).status_code == 403


def test_unknown_quote_is_404_envelope(client: TestClient, h: Harness) -> None:
    h.as_(UserRole.agent)
    res = client.get(f"{PREFIX}/{uuid.uuid4()}")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "QUOTE_NOT_FOUND"


def test_agent_walks_a_quote_through_underwriting(client: TestClient, h: Harness) -> None:
    h.as_(UserRole.agent)
    quote = seed_quote(h, QuoteStatus.draft)
    res = client.patch(f"{PREFIX}/{quote.id}", json={"effective_date": None})
    assert res.status_code == 422
    res = client.patch(f"{PREFIX}/{quote.id}", json={"notes": "checked"})
    assert res.status_code == 200 and res.json()["data"]["notes"] == "checked"
    res = client.post(f"{PREFIX}/{quote.id}/submit")
    assert res.status_code == 200 and res.json()["data"]["status"] == "pending_review"
    res = client.post(f"{PREFIX}/{quote.id}/approve")
    assert res.status_code == 200 and res.json()["data"]["status"] == "approved"
    res = client.post(f"{PREFIX}/{quote.id}/approve")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "INVALID_QUOTE_TRANSITION"


def test_reject_with_and_without_body(client: TestClient, h: Harness) -> None:
    h.as_(UserRole.manager)
    first = seed_quote(h, QuoteStatus.pending_review)
    second = seed_quote(h, QuoteStatus.pending_review)
    res = client.post(f"{PREFIX}/{first.id}/reject", json={"reason": "Too risky"})
    assert res.status_code == 200
    assert res.json()["data"]["decline_reasons"] == ["Too risky"]
    res = client.post(f"{PREFIX}/{second.id}/reject")
    assert res.status_code == 200 and res.json()["data"]["status"] == "rejected"


@pytest.mark.parametrize("action", ["submit", "approve", "reject"])
@pytest.mark.parametrize("role", [UserRole.customer, UserRole.adjuster])
def test_underwriting_actions_are_staff_only(
    client: TestClient, h: Harness, role: UserRole, action: str
) -> None:
    h.as_(role)
    quote = seed_quote(h, QuoteStatus.pending_review)
    assert client.post(f"{PREFIX}/{quote.id}/{action}").status_code == 403
    assert quote.status == QuoteStatus.pending_review


@pytest.mark.parametrize("role", [UserRole.customer, UserRole.adjuster])
def test_bind_is_agent_and_up(client: TestClient, h: Harness, role: UserRole) -> None:
    h.as_(role)
    quote = seed_quote(h, QuoteStatus.approved)
    assert client.post(f"{PREFIX}/{quote.id}/bind").status_code == 403
    assert quote.status == QuoteStatus.approved
