"""Assembles carrier documents from the database and files them in storage.

This is the seam between the pure renderers in ``services/pdf/`` and the rest of
the system. It is called from the endpoint layer after a lifecycle event
succeeds, which keeps the business services free of any dependency on PDF
generation or object storage — and gives the future Celery worker an obvious
place to take over.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from anyio import to_thread
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.billing import Payment, PremiumSchedule
from app.models.claim import Claim
from app.models.customer import Customer
from app.models.document import Document
from app.models.enums import DocumentOwnerType, DocumentType
from app.models.policy import (
    Beneficiary,
    Policy,
    PolicyAutoDetails,
    PolicyHomeDetails,
    PolicyLifeDetails,
)
from app.models.user import User
from app.services import document_service
from app.services.pdf import (
    DecisionLetterData,
    DeclarationData,
    PartyDetails,
    ReceiptData,
    render_claim_decision_letter,
    render_payment_receipt,
    render_policy_declaration,
)

logger = logging.getLogger(__name__)


def _money(value: Decimal | None) -> str:
    return "—" if value is None else f"${value:,.2f}"


def _humanize(value: str | None) -> str:
    return "—" if value is None else str(value).replace("_", " ").title()


def _included(flag: bool) -> str:
    return "Included" if flag else "Not included"


async def _party_for_customer(db: AsyncSession, customer_id: uuid.UUID) -> PartyDetails:
    customer = await db.scalar(select(Customer).where(Customer.id == customer_id))
    if customer is None:
        return PartyDetails(name="Valued Customer")

    user = await db.scalar(select(User).where(User.id == customer.user_id))
    name = (
        f"{user.first_name} {user.last_name}".strip()
        if user is not None
        else "Valued Customer"
    )

    city_line = ", ".join(part for part in [customer.city, customer.state] if part)
    if customer.zip:
        city_line = f"{city_line} {customer.zip}".strip()
    lines = [
        customer.address_line1,
        customer.address_line2,
        city_line or None,
    ]
    return PartyDetails(name=name, address_lines=[ln for ln in lines if ln])


async def _coverages_for(db: AsyncSession, policy: Policy) -> list[tuple[str, str]]:
    """Flatten the line-of-business detail row into printable coverage rows."""
    if policy.policy_type == "auto":
        auto = await db.scalar(
            select(PolicyAutoDetails).where(PolicyAutoDetails.policy_id == policy.id)
        )
        if auto is None:
            return []
        vehicle = " ".join(
            str(p) for p in [auto.year, auto.make, auto.model] if p is not None
        )
        return [
            ("Insured vehicle", vehicle or "—"),
            ("VIN", auto.vin),
            ("Coverage type", _humanize(auto.coverage_type)),
            ("Liability limit", _money(auto.liability_limit)),
            ("Collision deductible", _money(auto.collision_deductible)),
            ("Comprehensive deductible", _money(auto.comprehensive_deductible)),
            ("Uninsured motorist", _included(auto.uninsured_motorist)),
            ("Roadside assistance", _included(auto.roadside_assistance)),
            ("Rental reimbursement", _included(auto.rental_reimbursement)),
        ]

    if policy.policy_type == "home":
        home = await db.scalar(
            select(PolicyHomeDetails).where(PolicyHomeDetails.policy_id == policy.id)
        )
        if home is None:
            return []
        address = ", ".join(
            part
            for part in [
                home.property_address_line1,
                home.property_address_line2,
                home.city,
                home.state,
                home.zip,
            ]
            if part
        )
        return [
            ("Insured property", address or "—"),
            ("Construction", _humanize(home.construction_type)),
            ("Dwelling coverage", _money(home.dwelling_coverage)),
            ("Personal property", _money(home.personal_property_coverage)),
            ("Liability coverage", _money(home.liability_coverage)),
            ("Deductible", _money(home.deductible)),
            ("Flood coverage", _included(home.flood_coverage)),
            ("Earthquake coverage", _included(home.earthquake_coverage)),
        ]

    life = await db.scalar(
        select(PolicyLifeDetails).where(PolicyLifeDetails.policy_id == policy.id)
    )
    if life is None:
        return []
    return [
        ("Coverage amount", _money(life.coverage_amount)),
        ("Product", _humanize(life.life_type)),
        (
            "Term",
            f"{life.policy_term_years} years" if life.policy_term_years else "Whole life",
        ),
        ("Health class", _humanize(life.health_class)),
        ("Premium mode", _humanize(life.premium_mode)),
        ("Tobacco use", "Yes" if life.tobacco_user else "No"),
    ]


async def build_declaration_data(db: AsyncSession, policy: Policy) -> DeclarationData:
    schedules = await db.stream_scalars(
        select(PremiumSchedule)
        .where(PremiumSchedule.policy_id == policy.id)
        .order_by(PremiumSchedule.due_date)
        .execution_options(yield_per=500)
    )
    installments = [
        (s.due_date.isoformat(), _money(s.amount_due), _humanize(str(s.status)))
        async for s in schedules
    ]
    beneficiaries = await db.stream_scalars(
        select(Beneficiary)
        .where(Beneficiary.policy_id == policy.id)
        .execution_options(yield_per=500)
    )
    allocations = [
        (b.full_name, _humanize(b.relationship_type), f"{b.allocation_pct:.0f}%")
        async for b in beneficiaries
    ]

    return DeclarationData(
        policy_number=policy.policy_number,
        policy_type=str(policy.policy_type),
        status=str(policy.status),
        effective_date=policy.effective_date,
        expiration_date=policy.expiration_date,
        annual_premium=policy.annual_premium,
        payment_frequency=str(policy.payment_frequency),
        insured=await _party_for_customer(db, policy.customer_id),
        coverages=await _coverages_for(db, policy),
        installments=installments,
        beneficiaries=allocations,
    )


async def generate_policy_declaration(
    db: AsyncSession, policy: Policy, actor_id: uuid.UUID | None = None
) -> Document:
    """Render and file the declaration page for a bound policy."""
    data = await build_declaration_data(db, policy)
    # reportlab is synchronous and CPU-bound; keep it off the event loop.
    content = await to_thread.run_sync(render_policy_declaration, data)
    return await document_service.store_generated_document(
        db,
        owner_type=DocumentOwnerType.policy,
        owner_id=policy.id,
        document_type=DocumentType.policy_pdf,
        file_name=f"declaration-{policy.policy_number}.pdf",
        content=content,
        actor_id=actor_id,
        # Only one declaration is current at a time; a later one supersedes it.
        replace_existing=True,
    )


async def _decision_event(
    db: AsyncSession,
    claim: Claim,
    decision: str,
    event_id: uuid.UUID | None,
    actor_id: uuid.UUID | None,
) -> AuditLog | None:
    # Pre-deploy jobs identify only the actor and outcome.
    stmt = select(AuditLog).where(
        AuditLog.entity_type == "claim",
        AuditLog.entity_id == claim.id,
        AuditLog.action.in_(("claim.approved", "claim.rejected", "claim.dispute_resolved")),
    )
    if event_id is not None:
        stmt = stmt.where(AuditLog.id == event_id)
    elif actor_id is not None:
        stmt = stmt.where(AuditLog.actor_id == actor_id)
    events = await db.stream_scalars(
        stmt.order_by(AuditLog.created_at.desc()).execution_options(yield_per=500)
    )
    try:
        async for event in events:
            if (event.new_value or {}).get("status") == decision:
                return event
    finally:
        await events.close()
    if event_id is not None:
        raise ValueError("Decision event does not match claim and outcome")
    return None


async def build_decision_letter_data(
    db: AsyncSession, claim: Claim, *, decision: str, event: AuditLog | None = None
) -> DecisionLetterData:
    snapshot = (event.new_value or {}) if event else {}
    policy = await db.scalar(select(Policy).where(Policy.id == claim.policy_id))
    adjuster = (
        await db.scalar(select(User).where(User.id == claim.adjuster_id))
        if claim.adjuster_id
        else None
    )
    amount = None
    if decision == "approved":
        amount = Decimal(snapshot["approved_amount"]) if event else claim.approved_amount
    reason = None
    if decision == "rejected":
        reason = snapshot.get("reason")
        if event and event.action == "claim.dispute_resolved":
            # An upheld rejection keeps the original adjudicator's reason.
            original = await db.scalar(
                select(AuditLog)
                .where(
                    AuditLog.entity_type == "claim",
                    AuditLog.entity_id == claim.id,
                    AuditLog.action == "claim.rejected",
                    AuditLog.created_at <= event.created_at,
                )
                .order_by(AuditLog.created_at.desc())
                .limit(1)
            )
            if original:
                reason = (original.new_value or {}).get("reason")
        if reason is None:
            reason = await _latest_rejection_reason(
                db, claim, through=event.created_at if event else None
            )

    return DecisionLetterData(
        claim_number=claim.claim_number,
        policy_number=policy.policy_number if policy else "—",
        claim_type=str(claim.claim_type),
        decision=decision,
        decision_date=_utc_date(event.created_at if event else claim.updated_at),
        incident_date=claim.incident_date,
        reported_date=claim.reported_date,
        insured=await _party_for_customer(db, claim.customer_id),
        estimated_damage=claim.estimated_damage,
        approved_amount=amount,
        reason=reason,
        adjuster_name=(
            f"{adjuster.first_name} {adjuster.last_name}".strip() if adjuster else None
        ),
    )


async def _latest_rejection_reason(
    db: AsyncSession, claim: Claim, *, through: datetime | None = None
) -> str | None:
    """Recover the reason text the adjuster supplied when rejecting.

    Only the customer-facing note ``reject_claim`` writes counts: an internal
    note that happens to start with the same prefix must never be printed on
    the customer's letter.
    """
    from app.models.claim import ClaimNote
    from app.models.enums import ClaimNoteType

    stmt = select(ClaimNote).where(
        ClaimNote.claim_id == claim.id,
        ClaimNote.note_type == ClaimNoteType.customer_facing,
        ClaimNote.is_visible_to_customer.is_(True),
        ClaimNote.body.like("Claim rejected:%"),
    )
    if through is not None:
        stmt = stmt.where(ClaimNote.created_at <= through)
    note = await db.scalar(stmt.order_by(ClaimNote.created_at.desc()).limit(1))
    if note is None:
        return None
    return note.body.removeprefix("Claim rejected:").strip() or None


async def generate_claim_decision_letter(
    db: AsyncSession,
    claim: Claim,
    *,
    decision: str,
    actor_id: uuid.UUID | None = None,
    event_id: uuid.UUID | None = None,
) -> Document:
    """Render outside the lock, then serialize filing on the claim row."""
    event = await _decision_event(db, claim, decision, event_id, actor_id)
    suffix = f"-{event.id}" if event else ""
    file_name = f"decision-{claim.claim_number}-{decision}{suffix}.pdf"
    data = await build_decision_letter_data(db, claim, decision=decision, event=event)
    content = await to_thread.run_sync(render_claim_decision_letter, data)

    locked = await db.scalar(select(Claim.id).where(Claim.id == claim.id).with_for_update())
    if locked is None:
        raise ValueError("Claim disappeared before filing")
    existing = await db.scalar(
        select(Document).where(
            Document.owner_type == DocumentOwnerType.claim,
            Document.owner_id == claim.id,
            Document.document_type == DocumentType.claim_decision_letter,
            Document.file_name == file_name,
        )
    )
    if existing is not None:
        await db.commit()
        return existing

    # Storage writes the object first and commits the insert, releasing the lock.
    return await document_service.store_generated_document(
        db,
        owner_type=DocumentOwnerType.claim,
        owner_id=claim.id,
        document_type=DocumentType.claim_decision_letter,
        file_name=file_name,
        content=content,
        actor_id=actor_id,
        # Each decision is part of the claim's history, so letters accumulate:
        # a dispute that overturns a rejection produces a second letter.
        replace_existing=False,
    )


async def build_receipt_data(db: AsyncSession, payment: Payment) -> ReceiptData:
    """Collect the policy/claim context printed on a payment receipt."""
    schedule = (
        await db.scalar(
            select(PremiumSchedule).where(PremiumSchedule.id == payment.schedule_id)
        )
        if payment.schedule_id
        else None
    )
    policy = (
        await db.scalar(select(Policy).where(Policy.id == schedule.policy_id))
        if schedule is not None
        else None
    )
    claim = (
        await db.scalar(select(Claim).where(Claim.id == payment.claim_id))
        if payment.claim_id
        else None
    )
    if policy is None and claim is not None:
        policy = await db.scalar(select(Policy).where(Policy.id == claim.policy_id))

    paid_at: datetime = payment.processed_at or payment.created_at
    return ReceiptData(
        receipt_number=payment.reference_number or str(payment.id),
        payment_type=str(payment.payment_type),
        amount=payment.amount,
        currency=payment.currency or "USD",
        method=str(payment.method) if payment.method else None,
        status=str(payment.status),
        paid_on=_utc_date(paid_at),
        party=await _party_for_customer(db, payment.customer_id),
        policy_number=policy.policy_number if policy else None,
        claim_number=claim.claim_number if claim else None,
        installment_due_date=schedule.due_date if schedule else None,
        installment_amount=schedule.amount_due if schedule else None,
    )


def _utc_date(value: datetime | None) -> date:
    """The UTC calendar date of a timestamp; receipts label their dates as UTC.

    No business timezone is configured, so the receipt says "UTC" explicitly
    rather than implying a local date.
    """
    if value is None:
        return datetime.now(UTC).date()
    if value.tzinfo is None:
        return value.date()
    return value.astimezone(UTC).date()


def receipt_file_name(payment: Payment) -> str:
    """Download name; the endpoint still passes it through ``content_disposition``."""
    return f"receipt-{payment.reference_number or payment.id}.pdf"


async def render_receipt(db: AsyncSession, payment: Payment) -> bytes:
    """Render a receipt on demand.

    Receipts are rebuilt from the ledger on each request rather than filed in
    object storage: the payment row is the record, and a voided payment must
    never leave a downloadable receipt behind.
    """
    data = await build_receipt_data(db, payment)
    # reportlab is synchronous and CPU-bound; render in a worker thread so a
    # receipt request cannot stall other requests on the event loop.
    return await to_thread.run_sync(render_payment_receipt, data)


async def try_generate(coro, *, description: str) -> Document | None:
    """Run a generation coroutine without letting it fail the caller.

    Document generation is a side effect of a business event, not part of it. A
    storage outage must not roll back a bound policy or an adjudicated claim.
    """
    try:
        return await coro
    except Exception:
        logger.exception("Could not generate %s", description)
        return None
