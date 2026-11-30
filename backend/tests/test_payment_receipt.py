"""``GET /payments/{id}/receipt``: access rules, status gate and the PDF itself.

The route runs through FastAPI with auth and DB overridden. The fake session
answers ``scalar`` by the entity being selected, so the real access checks, data
assembly and reportlab rendering all run without Postgres.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.billing import Payment, PremiumSchedule
from app.models.claim import Claim
from app.models.customer import Customer
from app.models.enums import (
    PaymentMethod,
    PaymentStatus,
    PaymentType,
    PremiumScheduleStatus,
    UserRole,
)
from app.models.policy import Policy
from app.models.user import User
from app.services.pdf import PartyDetails, ReceiptData, render_payment_receipt
from tests.test_mfa import make_user
from tests.test_pdf_rendering import extract_text


class EntitySession:
    """Answers ``select(Model)`` with the row registered for that model."""

    def __init__(self, rows: dict[type, Any]) -> None:
        self.rows = rows

    async def scalar(self, statement):
        return self.rows.get(statement.column_descriptions[0]["entity"])


@pytest.fixture
def client():
    yield TestClient(app)
    app.dependency_overrides.clear()


def _payment(**overrides) -> Payment:
    fields: dict = {
        "id": uuid.uuid4(),
        "customer_id": uuid.uuid4(),
        "payment_type": PaymentType.premium,
        "amount": Decimal("107.04"),
        "currency": "USD",
        "method": PaymentMethod.ach,
        "status": PaymentStatus.completed,
        "reference_number": "ACH-20261130-ABC123",
        "processed_at": datetime(2026, 11, 30, 15, 0, tzinfo=UTC),
        "created_at": datetime(2026, 11, 30, 14, 0, tzinfo=UTC),
    }
    fields.update(overrides)
    return Payment(**fields)


def _setup(user: User, payment: Payment, *, owner_user: User | None = None) -> None:
    """Wire a payment, its installment/policy and its customer into the fake DB."""
    owner = owner_user or make_user(first_name="Dana", last_name="Whitfield")
    policy = Policy(id=uuid.uuid4(), policy_number="AUTO-2026-900001")
    schedule = PremiumSchedule(
        id=payment.schedule_id or uuid.uuid4(),
        policy_id=policy.id,
        due_date=date(2026, 12, 1),
        amount_due=Decimal("107.04"),
        status=PremiumScheduleStatus.paid,
    )
    payment.schedule_id = schedule.id
    customer = Customer(
        id=payment.customer_id,
        user_id=owner.id,
        address_line1="44 Lakeview Rd",
        city="Cleveland",
        state="OH",
        zip="44114",
    )
    if user.role == UserRole.customer and owner_user is None:
        # A customer who is not the owner: the session's one customer row is
        # the caller's own profile, which is not the payment's customer.
        customer = Customer(id=uuid.uuid4(), user_id=user.id)
    rows: dict[type, Any] = {
        Payment: payment,
        PremiumSchedule: schedule,
        Policy: policy,
        Customer: customer,
        User: owner,
    }

    async def _db():
        yield EntitySession(rows)

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = _db


def _url(payment: Payment) -> str:
    return f"/api/v1/payments/{payment.id}/receipt"


# --------------------------------------------------------------------------- #
# Access                                                                       #
# --------------------------------------------------------------------------- #
def test_customer_downloads_own_receipt(client) -> None:
    owner = make_user(role=UserRole.customer, first_name="Dana", last_name="Whitfield")
    payment = _payment()
    _setup(owner, payment, owner_user=owner)

    response = client.get(_url(payment))

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    assert response.content.startswith(b"%PDF")
    assert response.headers["content-disposition"].startswith(
        'attachment; filename="receipt-ACH-20261130-ABC123.pdf"'
    )
    text = extract_text(response.content)
    assert "Payment Receipt" in text
    assert "$107.04" in text
    assert "AUTO-2026-900001" in text
    assert "Dana Whitfield" in text


def test_customer_cannot_download_another_customers_receipt(client) -> None:
    payment = _payment()
    _setup(make_user(role=UserRole.customer), payment)

    response = client.get(_url(payment))

    assert response.status_code == 403
    assert response.json()["success"] is False


@pytest.mark.parametrize("role", [UserRole.agent, UserRole.manager, UserRole.super_admin])
def test_billing_staff_download_any_receipt(client, role) -> None:
    payment = _payment()
    _setup(make_user(role=role), payment)

    response = client.get(_url(payment))

    assert response.status_code == 200, response.text
    assert response.content.startswith(b"%PDF")


def test_adjuster_has_no_payment_access(client) -> None:
    payment = _payment()
    _setup(make_user(role=UserRole.adjuster), payment)

    assert client.get(_url(payment)).status_code == 403


def test_missing_payment_is_404(client) -> None:
    async def _db():
        yield EntitySession({})

    app.dependency_overrides[get_current_user] = lambda: make_user(role=UserRole.agent)
    app.dependency_overrides[get_db] = _db

    response = client.get(f"/api/v1/payments/{uuid.uuid4()}/receipt")

    assert response.status_code == 404


# --------------------------------------------------------------------------- #
# Status gate                                                                  #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "payment_status",
    [
        PaymentStatus.pending,
        PaymentStatus.failed,
        PaymentStatus.voided,
        PaymentStatus.refunded,
    ],
)
def test_only_completed_payments_have_receipts(client, payment_status) -> None:
    payment = _payment(status=payment_status)
    _setup(make_user(role=UserRole.agent), payment)

    response = client.get(_url(payment))

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "PAYMENT_NOT_COMPLETED"


def test_status_is_not_revealed_to_other_customers(client) -> None:
    payment = _payment(status=PaymentStatus.voided)
    _setup(make_user(role=UserRole.customer), payment)

    # Access is checked before status, so a stranger learns nothing about it.
    assert client.get(_url(payment)).status_code == 403


# --------------------------------------------------------------------------- #
# Filename and rendering                                                       #
# --------------------------------------------------------------------------- #
def test_agent_keyed_reference_cannot_break_the_header(client) -> None:
    payment = _payment(
        method=PaymentMethod.check, reference_number='CHK"1001\r\nX-Evil: 1/<b>'
    )
    _setup(make_user(role=UserRole.agent), payment)

    response = client.get(_url(payment))

    assert response.status_code == 200, response.text
    disposition = response.headers["content-disposition"]
    assert "\r" not in disposition and "\n" not in disposition
    assert "x-evil" not in {k.lower() for k in response.headers}
    assert disposition.startswith('attachment; filename="receipt-CHK1001X-Evil: 1<b>.pdf"')
    # The markup-looking reference is printed literally, not parsed.
    assert "<b>" in extract_text(response.content)


def test_claim_payout_renders_as_confirmation() -> None:
    pdf = render_payment_receipt(
        ReceiptData(
            receipt_number="ACH-20261130-PAYOUT",
            payment_type="claim_payout",
            amount=Decimal("4250.00"),
            currency="USD",
            method="ach",
            status="completed",
            paid_on=date(2026, 11, 30),
            party=PartyDetails(name="Dana Whitfield"),
            policy_number="AUTO-2026-900001",
            claim_number="CLM-2026-900004",
        )
    )

    assert pdf.startswith(b"%PDF")
    text = extract_text(pdf)
    assert "Claim Payout Confirmation" in text
    assert "CLM-2026-900004" in text
    assert "$4,250.00" in text
    assert "ACH bank transfer" in text


def test_payout_receipt_reads_claim_context(client) -> None:
    owner = make_user(role=UserRole.customer)
    claim = Claim(id=uuid.uuid4(), claim_number="CLM-2026-900004", policy_id=uuid.uuid4())
    payment = _payment(
        payment_type=PaymentType.claim_payout, claim_id=claim.id, schedule_id=None
    )
    policy = Policy(id=claim.policy_id, policy_number="HOME-2026-900001")
    customer = Customer(id=payment.customer_id, user_id=owner.id)
    rows: dict[type, Any] = {
        Payment: payment,
        Claim: claim,
        Policy: policy,
        Customer: customer,
        User: owner,
    }

    async def _db():
        yield EntitySession(rows)

    app.dependency_overrides[get_current_user] = lambda: owner
    app.dependency_overrides[get_db] = _db

    response = client.get(_url(payment))

    assert response.status_code == 200, response.text
    text = extract_text(response.content)
    assert "Claim Payout Confirmation" in text
    assert "CLM-2026-900004" in text
    assert "HOME-2026-900001" in text


def test_receipt_date_is_the_utc_date_and_says_so() -> None:
    from datetime import timedelta, timezone

    from app.services.pdf_service import _utc_date

    # 8 pm US Eastern on Nov 29 is already Nov 30 in UTC; the receipt prints the
    # UTC date and labels it, since no business timezone is configured.
    eastern = timezone(timedelta(hours=-5))
    assert _utc_date(datetime(2026, 11, 29, 20, 0, tzinfo=eastern)) == date(2026, 11, 30)
    assert _utc_date(datetime(2026, 11, 30, 1, 0)) == date(2026, 11, 30)
    assert isinstance(_utc_date(None), date)

    pdf = render_payment_receipt(
        ReceiptData(
            receipt_number="ACH-20261130-ABC123",
            payment_type="premium",
            amount=Decimal("107.04"),
            currency="USD",
            method="ach",
            status="completed",
            paid_on=date(2026, 11, 30),
            party=PartyDetails(name="Dana Whitfield"),
        )
    )
    text = extract_text(pdf)
    assert "Date processed (UTC)" in text
    assert "2026-11-30 (UTC)" in text
