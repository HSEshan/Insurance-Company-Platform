"""``pdf_service``: assembling carrier documents from database rows.

The renderers in ``services/pdf/`` are covered by ``test_pdf_rendering``; these
tests cover the seam above them: which rows are read, how they are flattened
into printable values, and what is handed to ``document_service`` for filing.
The database is ``MemoryDB`` (real query evaluation), storage is stubbed at
``document_service.store_generated_document``, and the PDFs are really rendered
and read back with a PDF reader.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.models.audit import AuditLog
from app.models.billing import Payment, PremiumSchedule
from app.models.claim import Claim, ClaimNote
from app.models.customer import Customer
from app.models.document import Document
from app.models.enums import (
    AutoCoverageType,
    BeneficiaryRelationship,
    ClaimNoteType,
    ClaimType,
    ConstructionType,
    DocumentOwnerType,
    DocumentType,
    HealthClass,
    LifeType,
    PaymentFrequency,
    PaymentMethod,
    PaymentStatus,
    PaymentType,
    PolicyStatus,
    PolicyType,
    PremiumMode,
    PremiumScheduleStatus,
    UserRole,
)
from app.models.policy import (
    Beneficiary,
    Policy,
    PolicyAutoDetails,
    PolicyHomeDetails,
    PolicyLifeDetails,
)
from app.services import pdf_service
from tests.memory_db import MemoryDB
from tests.test_mfa import make_user
from tests.test_pdf_rendering import extract_text


# --------------------------------------------------------------------------- #
# Builders                                                                     #
# --------------------------------------------------------------------------- #
def _customer_with_user(**customer_fields: Any) -> tuple[Customer, Any]:
    user = make_user(first_name="Dana", last_name="Whitfield")
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "user_id": user.id,
        "address_line1": "44 Lakeview Rd",
        "address_line2": "Apt 2",
        "city": "Cleveland",
        "state": "OH",
        "zip": "44114",
    }
    fields.update(customer_fields)
    return Customer(**fields), user


def _policy(customer: Customer, policy_type: PolicyType, **overrides: Any) -> Policy:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "policy_number": f"{policy_type.value.upper()}-2026-000123",
        "customer_id": customer.id,
        "policy_type": policy_type,
        "status": PolicyStatus.active,
        "effective_date": date(2026, 1, 1),
        "expiration_date": date(2026, 12, 31),
        "annual_premium": Decimal("1284.50"),
        "payment_frequency": PaymentFrequency.monthly,
    }
    fields.update(overrides)
    return Policy(**fields)


def _schedule(
    policy: Policy, due: date, status=PremiumScheduleStatus.upcoming
) -> PremiumSchedule:
    return PremiumSchedule(
        id=uuid.uuid4(),
        policy_id=policy.id,
        due_date=due,
        amount_due=Decimal("107.04"),
        status=status,
    )


def _claim(customer: Customer, policy: Policy, **overrides: Any) -> Claim:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "claim_number": "CLM-2026-004521",
        "policy_id": policy.id,
        "customer_id": customer.id,
        "claim_type": ClaimType.auto_collision,
        "incident_date": date(2026, 6, 1),
        "reported_date": date(2026, 6, 3),
        "description": "Rear-ended at a light.",
        "estimated_damage": Decimal("3200.00"),
        "approved_amount": Decimal("2950.00"),
    }
    fields.update(overrides)
    return Claim(**fields)


def _note(claim: Claim, body: str, minutes: int, **overrides: Any) -> ClaimNote:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "claim_id": claim.id,
        "note_type": ClaimNoteType.customer_facing,
        "body": body,
        "is_visible_to_customer": True,
        "created_at": datetime(2026, 6, 10, 12, 0, tzinfo=UTC) + timedelta(minutes=minutes),
    }
    fields.update(overrides)
    return ClaimNote(**fields)


@pytest.fixture
def filed(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Capture what would be filed in object storage, and return a Document."""
    calls: list[dict[str, Any]] = []

    async def _store(db, **kwargs):
        calls.append(kwargs)
        return Document(id=uuid.uuid4(), file_name=kwargs["file_name"])

    monkeypatch.setattr(pdf_service.document_service, "store_generated_document", _store)
    return calls


# --------------------------------------------------------------------------- #
# Formatting helpers                                                           #
# --------------------------------------------------------------------------- #
def test_money_humanize_and_included_helpers() -> None:
    assert pdf_service._money(None) == "—"
    assert pdf_service._money(Decimal("1234567.5")) == "$1,234,567.50"
    assert pdf_service._humanize(None) == "—"
    assert pdf_service._humanize("full_coverage") == "Full Coverage"
    assert pdf_service._humanize(AutoCoverageType.liability_only) == "Liability Only"
    assert pdf_service._included(True) == "Included"
    assert pdf_service._included(False) == "Not included"


def test_receipt_file_name_prefers_the_reference_number() -> None:
    payment = Payment(id=uuid.uuid4(), reference_number="ACH-20261130-ABC123")
    assert pdf_service.receipt_file_name(payment) == "receipt-ACH-20261130-ABC123.pdf"
    payment.reference_number = None
    assert pdf_service.receipt_file_name(payment) == f"receipt-{payment.id}.pdf"


# --------------------------------------------------------------------------- #
# Insured party                                                                #
# --------------------------------------------------------------------------- #
async def test_party_uses_the_users_name_and_full_address() -> None:
    customer, user = _customer_with_user()
    party = await pdf_service._party_for_customer(MemoryDB(customer, user), customer.id)

    assert party.name == "Dana Whitfield"
    assert party.address_lines == ["44 Lakeview Rd", "Apt 2", "Cleveland, OH 44114"]


async def test_party_for_an_unknown_customer_is_a_generic_addressee() -> None:
    party = await pdf_service._party_for_customer(MemoryDB(), uuid.uuid4())
    assert party.name == "Valued Customer"
    assert party.address_lines == []


async def test_party_without_a_user_row_keeps_the_address() -> None:
    customer, _ = _customer_with_user(address_line2=None)
    party = await pdf_service._party_for_customer(MemoryDB(customer), customer.id)

    assert party.name == "Valued Customer"
    assert party.address_lines == ["44 Lakeview Rd", "Cleveland, OH 44114"]


@pytest.mark.parametrize(
    ("city", "state", "zip_code", "expected"),
    [
        (None, "OH", "44114", ["OH 44114"]),
        ("Cleveland", None, None, ["Cleveland"]),
        (None, None, "44114", ["44114"]),
        (None, None, None, []),
    ],
)
async def test_party_city_line_skips_missing_parts(city, state, zip_code, expected) -> None:
    customer, user = _customer_with_user(
        address_line1=None, address_line2=None, city=city, state=state, zip=zip_code
    )
    party = await pdf_service._party_for_customer(MemoryDB(customer, user), customer.id)
    assert party.address_lines == expected


# --------------------------------------------------------------------------- #
# Coverage rows per line of business                                           #
# --------------------------------------------------------------------------- #
async def test_auto_coverages_are_flattened_in_print_order() -> None:
    customer, _ = _customer_with_user()
    policy = _policy(customer, PolicyType.auto)
    auto = PolicyAutoDetails(
        id=uuid.uuid4(),
        policy_id=policy.id,
        vin="1HGCM82633A004352",
        year=2021,
        make="Honda",
        model="Accord",
        coverage_type=AutoCoverageType.full_coverage,
        liability_limit=Decimal("100000"),
        collision_deductible=Decimal("500"),
        comprehensive_deductible=None,
        uninsured_motorist=True,
        roadside_assistance=False,
        rental_reimbursement=True,
    )
    rows = await pdf_service._coverages_for(MemoryDB(auto), policy)

    assert rows == [
        ("Insured vehicle", "2021 Honda Accord"),
        ("VIN", "1HGCM82633A004352"),
        ("Coverage type", "Full Coverage"),
        ("Liability limit", "$100,000.00"),
        ("Collision deductible", "$500.00"),
        ("Comprehensive deductible", "—"),
        ("Uninsured motorist", "Included"),
        ("Roadside assistance", "Not included"),
        ("Rental reimbursement", "Included"),
    ]


async def test_auto_vehicle_without_year_make_model_prints_a_dash() -> None:
    customer, _ = _customer_with_user()
    policy = _policy(customer, PolicyType.auto)
    auto = PolicyAutoDetails(
        id=uuid.uuid4(),
        policy_id=policy.id,
        vin="1HGCM82633A004352",
        uninsured_motorist=False,
        roadside_assistance=False,
        rental_reimbursement=False,
    )
    rows = dict(await pdf_service._coverages_for(MemoryDB(auto), policy))
    assert rows["Insured vehicle"] == "—"
    assert rows["Coverage type"] == "—"


async def test_home_coverages_are_flattened_in_print_order() -> None:
    customer, _ = _customer_with_user()
    policy = _policy(customer, PolicyType.home)
    home = PolicyHomeDetails(
        id=uuid.uuid4(),
        policy_id=policy.id,
        property_address_line1="12 Elm St",
        property_address_line2="Unit B",
        city="Akron",
        state="OH",
        zip="44308",
        construction_type=ConstructionType.masonry,
        dwelling_coverage=Decimal("350000"),
        personal_property_coverage=Decimal("175000"),
        liability_coverage=Decimal("300000"),
        deductible=Decimal("1000"),
        flood_coverage=False,
        earthquake_coverage=True,
    )
    rows = await pdf_service._coverages_for(MemoryDB(home), policy)

    assert rows == [
        ("Insured property", "12 Elm St, Unit B, Akron, OH, 44308"),
        ("Construction", "Masonry"),
        ("Dwelling coverage", "$350,000.00"),
        ("Personal property", "$175,000.00"),
        ("Liability coverage", "$300,000.00"),
        ("Deductible", "$1,000.00"),
        ("Flood coverage", "Not included"),
        ("Earthquake coverage", "Included"),
    ]


async def test_home_without_an_address_prints_a_dash() -> None:
    customer, _ = _customer_with_user()
    policy = _policy(customer, PolicyType.home)
    home = PolicyHomeDetails(
        id=uuid.uuid4(), policy_id=policy.id, flood_coverage=False, earthquake_coverage=False
    )
    rows = dict(await pdf_service._coverages_for(MemoryDB(home), policy))
    assert rows["Insured property"] == "—"


@pytest.mark.parametrize(
    ("term_years", "expected_term"), [(20, "20 years"), (None, "Whole life")]
)
async def test_life_coverages_print_term_or_whole_life(term_years, expected_term) -> None:
    customer, _ = _customer_with_user()
    policy = _policy(customer, PolicyType.life)
    life = PolicyLifeDetails(
        id=uuid.uuid4(),
        policy_id=policy.id,
        coverage_amount=Decimal("500000"),
        policy_term_years=term_years,
        life_type=LifeType.term if term_years else LifeType.whole,
        tobacco_user=term_years is None,
        health_class=HealthClass.preferred_plus,
        premium_mode=PremiumMode.level,
    )
    rows = await pdf_service._coverages_for(MemoryDB(life), policy)

    assert rows == [
        ("Coverage amount", "$500,000.00"),
        ("Product", "Term" if term_years else "Whole"),
        ("Term", expected_term),
        ("Health class", "Preferred Plus"),
        ("Premium mode", "Level"),
        ("Tobacco use", "No" if term_years else "Yes"),
    ]


@pytest.mark.parametrize("policy_type", list(PolicyType))
async def test_missing_detail_row_means_no_coverage_rows(policy_type) -> None:
    customer, _ = _customer_with_user()
    policy = _policy(customer, policy_type)
    # A detail row for a *different* policy must not be picked up.
    other = _policy(customer, policy_type, id=uuid.uuid4())
    db = MemoryDB(
        PolicyAutoDetails(id=uuid.uuid4(), policy_id=other.id, vin="X"),
        PolicyHomeDetails(id=uuid.uuid4(), policy_id=other.id),
        PolicyLifeDetails(id=uuid.uuid4(), policy_id=other.id, coverage_amount=Decimal("1")),
    )
    assert await pdf_service._coverages_for(db, policy) == []


# --------------------------------------------------------------------------- #
# Declaration page                                                             #
# --------------------------------------------------------------------------- #
async def test_declaration_data_orders_installments_and_lists_beneficiaries() -> None:
    customer, user = _customer_with_user()
    policy = _policy(customer, PolicyType.life)
    later = _schedule(policy, date(2026, 3, 1))
    earlier = _schedule(policy, date(2026, 2, 1), status=PremiumScheduleStatus.paid)
    stranger = _schedule(_policy(customer, PolicyType.life), date(2026, 1, 1))
    db = MemoryDB(
        customer,
        user,
        policy,
        later,
        earlier,
        stranger,
        PolicyLifeDetails(
            id=uuid.uuid4(), policy_id=policy.id, coverage_amount=Decimal("250000")
        ),
        Beneficiary(
            id=uuid.uuid4(),
            policy_id=policy.id,
            full_name="Sam Whitfield",
            relationship_type=BeneficiaryRelationship.spouse,
            allocation_pct=Decimal("75.00"),
        ),
        Beneficiary(
            id=uuid.uuid4(),
            policy_id=policy.id,
            full_name="Alex Whitfield",
            relationship_type=None,
            allocation_pct=Decimal("25.00"),
        ),
    )

    data = await pdf_service.build_declaration_data(db, policy)

    assert data.policy_number == policy.policy_number
    assert data.policy_type == "life"
    assert data.status == "active"
    assert data.payment_frequency == "monthly"
    assert data.annual_premium == Decimal("1284.50")
    assert data.insured.name == "Dana Whitfield"
    assert data.installments == [
        ("2026-02-01", "$107.04", "Paid"),
        ("2026-03-01", "$107.04", "Upcoming"),
    ]
    assert data.beneficiaries == [
        ("Sam Whitfield", "Spouse", "75%"),
        ("Alex Whitfield", "—", "25%"),
    ]
    assert ("Coverage amount", "$250,000.00") in data.coverages


async def test_generate_policy_declaration_files_a_replacing_pdf(filed) -> None:
    customer, user = _customer_with_user()
    policy = _policy(customer, PolicyType.auto)
    db = MemoryDB(
        customer,
        user,
        policy,
        _schedule(policy, date(2026, 1, 1)),
        PolicyAutoDetails(
            id=uuid.uuid4(),
            policy_id=policy.id,
            vin="1HGCM82633A004352",
            make="Honda",
            uninsured_motorist=False,
            roadside_assistance=False,
            rental_reimbursement=False,
        ),
    )
    actor = uuid.uuid4()

    document = await pdf_service.generate_policy_declaration(db, policy, actor)

    assert document.file_name == "declaration-AUTO-2026-000123.pdf"
    [call] = filed
    assert call["owner_type"] == DocumentOwnerType.policy
    assert call["owner_id"] == policy.id
    assert call["document_type"] == DocumentType.policy_pdf
    assert call["file_name"] == "declaration-AUTO-2026-000123.pdf"
    assert call["actor_id"] == actor
    assert call["replace_existing"] is True
    assert call["content"].startswith(b"%PDF")
    text = extract_text(call["content"])
    assert "AUTO-2026-000123" in text
    assert "Dana Whitfield" in text
    assert "1HGCM82633A004352" in text


# --------------------------------------------------------------------------- #
# Claim decision letter                                                        #
# --------------------------------------------------------------------------- #
async def test_approval_letter_data_reads_policy_adjuster_and_insured() -> None:
    customer, user = _customer_with_user()
    policy = _policy(customer, PolicyType.auto)
    adjuster = make_user(
        role=UserRole.adjuster, first_name="Riley", last_name="Moss", email="r@insureco.com"
    )
    claim = _claim(customer, policy, adjuster_id=adjuster.id)
    # Approval letters never look up a rejection reason.
    rejection = _note(claim, "Claim rejected: x", 0)
    db = MemoryDB(customer, user, policy, adjuster, claim, rejection)

    data = await pdf_service.build_decision_letter_data(db, claim, decision="approved")

    assert data.claim_number == "CLM-2026-004521"
    assert data.policy_number == policy.policy_number
    assert data.claim_type == "auto_collision"
    assert data.decision == "approved"
    assert data.decision_date == date.today()
    assert data.incident_date == date(2026, 6, 1)
    assert data.reported_date == date(2026, 6, 3)
    assert data.insured.name == "Dana Whitfield"
    assert data.estimated_damage == Decimal("3200.00")
    assert data.approved_amount == Decimal("2950.00")
    assert data.reason is None
    assert data.adjuster_name == "Riley Moss"


async def test_letter_without_policy_or_adjuster_uses_placeholders() -> None:
    customer, user = _customer_with_user()
    policy = _policy(customer, PolicyType.auto)
    claim = _claim(customer, policy, adjuster_id=None)
    data = await pdf_service.build_decision_letter_data(
        MemoryDB(customer, user, claim), claim, decision="approved"
    )
    assert data.policy_number == "—"
    assert data.adjuster_name is None


async def test_letter_names_no_adjuster_when_the_user_row_is_gone() -> None:
    customer, user = _customer_with_user()
    policy = _policy(customer, PolicyType.auto)
    claim = _claim(customer, policy, adjuster_id=uuid.uuid4())
    data = await pdf_service.build_decision_letter_data(
        MemoryDB(customer, user, policy, claim), claim, decision="approved"
    )
    assert data.adjuster_name is None


async def test_rejection_reason_is_the_latest_rejection_note() -> None:
    customer, user = _customer_with_user()
    policy = _policy(customer, PolicyType.auto)
    claim = _claim(customer, policy)
    other_claim = _claim(customer, policy, id=uuid.uuid4())
    db = MemoryDB(
        customer,
        user,
        policy,
        claim,
        _note(claim, "Claim rejected: Damage predates the policy.", 0),
        _note(claim, "Claim rejected:   Not a covered peril.  ", 30),
        _note(claim, "Please send photos of the damage.", 60),
        _note(other_claim, "Claim rejected: someone else's claim", 90),
    )

    data = await pdf_service.build_decision_letter_data(db, claim, decision="rejected")

    assert data.reason == "Not a covered peril."


async def test_rejection_reason_is_none_without_a_note_or_with_an_empty_one() -> None:
    customer, user = _customer_with_user()
    policy = _policy(customer, PolicyType.auto)
    claim = _claim(customer, policy)
    db = MemoryDB(customer, user, policy, claim)
    assert await pdf_service._latest_rejection_reason(db, claim) is None

    db.add(_note(claim, "Claim rejected:   ", 0))
    assert await pdf_service._latest_rejection_reason(db, claim) is None


async def test_internal_note_never_becomes_the_printed_rejection_reason() -> None:
    customer, user = _customer_with_user()
    policy = _policy(customer, PolicyType.auto)
    claim = _claim(customer, policy)
    db = MemoryDB(
        customer,
        user,
        policy,
        claim,
        _note(claim, "Claim rejected: Not a covered peril.", 0),
        # Written after the decision (e.g. while the letter task was queued).
        _note(
            claim,
            "Claim rejected: SIU suspects a staged accident, do not disclose.",
            5,
            note_type=ClaimNoteType.investigation,
            is_visible_to_customer=False,
        ),
    )

    data = await pdf_service.build_decision_letter_data(db, claim, decision="rejected")

    assert data.reason == "Not a covered peril."


@pytest.mark.parametrize("decision", ["approved", "rejected"])
async def test_generate_claim_decision_letter_files_an_accumulating_pdf(
    filed, decision
) -> None:
    customer, user = _customer_with_user()
    policy = _policy(customer, PolicyType.auto)
    claim = _claim(customer, policy)
    db = MemoryDB(
        customer, user, policy, claim, _note(claim, "Claim rejected: Not a covered peril.", 0)
    )

    document = await pdf_service.generate_claim_decision_letter(
        db, claim, decision=decision
    )

    assert document.file_name == f"decision-CLM-2026-004521-{decision}.pdf"
    [call] = filed
    assert call["owner_type"] == DocumentOwnerType.claim
    assert call["owner_id"] == claim.id
    assert call["document_type"] == DocumentType.claim_decision_letter
    assert call["actor_id"] is None
    assert call["replace_existing"] is False
    text = extract_text(call["content"])
    assert "CLM-2026-004521" in text
    assert ("Not a covered peril." in text) is (decision == "rejected")


# --------------------------------------------------------------------------- #
# Receipts                                                                     #
# --------------------------------------------------------------------------- #
def _payment(customer: Customer, **overrides: Any) -> Payment:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "customer_id": customer.id,
        "payment_type": PaymentType.premium,
        "amount": Decimal("107.04"),
        "currency": "USD",
        "method": PaymentMethod.ach,
        "status": PaymentStatus.completed,
        "reference_number": "ACH-20261130-ABC123",
        "processed_at": datetime(2026, 11, 30, 15, 0, tzinfo=UTC),
        "created_at": datetime(2026, 11, 29, 14, 0, tzinfo=UTC),
    }
    fields.update(overrides)
    return Payment(**fields)


async def test_premium_receipt_reads_installment_and_policy() -> None:
    customer, user = _customer_with_user()
    policy = _policy(customer, PolicyType.auto)
    schedule = _schedule(policy, date(2026, 12, 1), status=PremiumScheduleStatus.paid)
    payment = _payment(customer, schedule_id=schedule.id)

    data = await pdf_service.build_receipt_data(
        MemoryDB(customer, user, policy, schedule), payment
    )

    assert data.receipt_number == "ACH-20261130-ABC123"
    assert data.payment_type == "premium"
    assert data.method == "ach"
    assert data.status == "completed"
    assert data.paid_on == date(2026, 11, 30)
    assert data.party.name == "Dana Whitfield"
    assert data.policy_number == policy.policy_number
    assert data.claim_number is None
    assert data.installment_due_date == date(2026, 12, 1)
    assert data.installment_amount == Decimal("107.04")


async def test_receipt_falls_back_to_id_created_at_and_usd() -> None:
    customer, user = _customer_with_user()
    payment = _payment(
        customer,
        reference_number=None,
        processed_at=None,
        method=None,
        currency="",
        payment_type=PaymentType.fee,
    )

    data = await pdf_service.build_receipt_data(MemoryDB(customer, user), payment)

    assert data.receipt_number == str(payment.id)
    assert data.paid_on == date(2026, 11, 29)
    assert data.currency == "USD"
    assert data.method is None
    assert data.policy_number is None
    assert data.installment_due_date is None
    assert data.installment_amount is None


async def test_payout_receipt_takes_the_policy_from_the_claim() -> None:
    customer, user = _customer_with_user()
    policy = _policy(customer, PolicyType.home)
    claim = _claim(customer, policy, claim_number="CLM-2026-900004")
    payment = _payment(customer, payment_type=PaymentType.claim_payout, claim_id=claim.id)

    data = await pdf_service.build_receipt_data(
        MemoryDB(customer, user, policy, claim), payment
    )

    assert data.claim_number == "CLM-2026-900004"
    assert data.policy_number == policy.policy_number


async def test_receipt_with_dangling_references_still_builds() -> None:
    customer, user = _customer_with_user()
    payment = _payment(customer, schedule_id=uuid.uuid4(), claim_id=uuid.uuid4())

    data = await pdf_service.build_receipt_data(MemoryDB(customer, user), payment)

    assert data.policy_number is None
    assert data.claim_number is None
    assert data.installment_due_date is None


async def test_render_receipt_returns_pdf_bytes() -> None:
    customer, user = _customer_with_user()
    payment = _payment(customer)
    pdf = await pdf_service.render_receipt(MemoryDB(customer, user), payment)

    assert pdf.startswith(b"%PDF")
    text = extract_text(pdf)
    assert "ACH-20261130-ABC123" in text
    assert "$107.04" in text


# --------------------------------------------------------------------------- #
# try_generate                                                                 #
# --------------------------------------------------------------------------- #
async def test_try_generate_returns_the_document() -> None:
    document = Document(id=uuid.uuid4())

    async def _ok() -> Document:
        return document

    assert await pdf_service.try_generate(_ok(), description="declaration") is document


async def test_try_generate_swallows_and_logs_failures(caplog) -> None:
    async def _boom() -> Document:
        raise ConnectionError("minio is down")

    with caplog.at_level(logging.ERROR, logger=pdf_service.logger.name):
        assert await pdf_service.try_generate(_boom(), description="letter X") is None

    [record] = caplog.records
    assert record.getMessage() == "Could not generate letter X"
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], ConnectionError)


async def test_decision_retry_returns_original_document(monkeypatch) -> None:
    customer, user = _customer_with_user()
    policy = _policy(customer, PolicyType.auto)
    claim = _claim(customer, policy)
    db = MemoryDB(customer, user, policy, claim)
    uploads = []
    statements = []
    scalar = db.scalar

    async def record(stmt):
        statements.append(str(stmt.compile(dialect=postgresql.dialect())))
        return await scalar(stmt)

    monkeypatch.setattr(db, "scalar", record)

    async def put(*args):
        if not uploads:
            uploads.append(None)
            raise OSError("storage unavailable")
        uploads.append(args)

    monkeypatch.setattr(pdf_service.document_service.storage, "put_object", put)
    generate = pdf_service.generate_claim_decision_letter
    with pytest.raises(OSError):
        await generate(db, claim, decision="approved")
    assert not db.rows(Document)
    first = await generate(db, claim, decision="approved")
    retry = await generate(db, claim, decision="approved")
    assert retry.id == first.id
    assert db.rows(Document) == [first]
    assert len(uploads) == 2
    assert "FROM claims" in statements[-2] and "FOR UPDATE" in statements[-2]
    assert "FROM documents" in statements[-1]


async def test_delayed_letters_use_their_own_decision(monkeypatch) -> None:
    customer, user = _customer_with_user()
    policy = _policy(customer, PolicyType.auto)
    claim = _claim(customer, policy)
    original = _note(claim, "Claim rejected: Excluded damage", 0)
    later = _note(claim, "Claim rejected: Different reason", 5000)

    def event(day, action, **snapshot):
        return AuditLog(
            id=uuid.uuid4(),
            entity_type="claim",
            entity_id=claim.id,
            action=action,
            created_at=datetime(2026, 6, day, 12, tzinfo=UTC),
            new_value=snapshot,
        )

    rejected = event(10, "claim.rejected", status="rejected", reason="Excluded damage")
    upheld = event(11, "claim.dispute_resolved", status="rejected", outcome="upheld")
    approved = event(12, "claim.dispute_resolved", status="approved", approved_amount="500")
    db = MemoryDB(customer, user, policy, claim, original, later, rejected, upheld, approved)
    rendered = []

    async def put(*args):
        pass

    def render(data):
        rendered.append(data)
        return b"pdf"

    monkeypatch.setattr(pdf_service.document_service.storage, "put_object", put)
    monkeypatch.setattr(pdf_service, "render_claim_decision_letter", render)
    generate = pdf_service.generate_claim_decision_letter
    await generate(db, claim, decision="approved", event_id=approved.id)
    await generate(db, claim, decision="rejected", event_id=rejected.id)
    last = await generate(db, claim, decision="rejected", event_id=upheld.id)
    legacy = await generate(db, claim, decision="rejected")

    assert legacy.id == last.id
    assert len(db.rows(Document)) == 3
    assert rendered[0].approved_amount == Decimal("500")
    assert [data.decision_date for data in rendered[:3]] == [
        date(2026, 6, day) for day in (12, 10, 11)
    ]
    assert rendered[1].reason == rendered[2].reason == "Excluded damage"
