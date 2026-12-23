"""Customer management business logic."""

from __future__ import annotations

import uuid

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, selectinload
from sqlalchemy.sql import ColumnElement

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.core.security import encrypt_pii, hash_password
from app.core.text_search import LIKE_ESCAPE, escape_like
from app.models.audit import AuditLog
from app.models.billing import Payment, PremiumSchedule
from app.models.claim import Claim, ClaimNote
from app.models.customer import Customer
from app.models.document import Document
from app.models.enums import UserRole
from app.models.policy import Endorsement, Policy
from app.models.quote import Quote
from app.models.user import User
from app.schemas.customer import CustomerCreate, CustomerRead, CustomerUpdate
from app.services import audit_service, document_service, verification_service


def _mask_ssn(last4: str | None) -> str | None:
    return f"***-**-{last4}" if last4 else None


def to_read(customer: Customer) -> CustomerRead:
    """Build a masked, user-enriched read model from a Customer ORM object."""
    user = customer.user
    return CustomerRead(
        id=customer.id,
        user_id=customer.user_id,
        first_name=user.first_name if user else None,
        last_name=user.last_name if user else None,
        email=user.email if user else None,
        phone=user.phone if user else None,
        date_of_birth=customer.date_of_birth,
        ssn_masked=_mask_ssn(customer.ssn_last4),
        dl_number=customer.dl_number,
        dl_state=customer.dl_state,
        dl_expiry=customer.dl_expiry,
        address_line1=customer.address_line1,
        address_line2=customer.address_line2,
        city=customer.city,
        state=customer.state,
        zip=customer.zip,
        country=customer.country,
        credit_score=customer.credit_score,
        risk_tier=customer.risk_tier,
        created_at=customer.created_at,
    )


async def create_customer(
    db: AsyncSession, payload: CustomerCreate, *, actor: User | None = None
) -> Customer:
    email = str(payload.email)
    existing = await db.scalar(select(User).where(User.email == email))
    if existing is not None:
        raise ConflictError(
            "An account with this email already exists.", code="EMAIL_TAKEN"
        )

    user = User(
        email=email,
        hashed_password=hash_password(payload.password),
        first_name=payload.first_name,
        last_name=payload.last_name,
        phone=payload.phone,
        role=UserRole.customer,
    )
    customer = Customer(
        date_of_birth=payload.date_of_birth,
        ssn_last4=payload.ssn[-4:] if payload.ssn else None,
        ssn_encrypted=encrypt_pii(payload.ssn),
        dl_number=payload.dl_number,
        dl_state=payload.dl_state,
        dl_expiry=payload.dl_expiry,
        address_line1=payload.address_line1,
        address_line2=payload.address_line2,
        city=payload.city,
        state=payload.state,
        zip=payload.zip,
        country=payload.country,
    )
    user.customer = customer
    db.add(user)
    await db.flush()
    # Field names only: the payload carries PII (SSN, DL number, DOB).
    await audit_service.record(
        db,
        action="customer.created",
        entity_type="customer",
        entity_id=customer.id,
        actor=actor,
        new_value={"fields": sorted(payload.model_dump(exclude_unset=True))},
    )
    await audit_service.record(
        db,
        actor=actor,
        action="user.created",
        entity_type="user",
        entity_id=user.id,
        new_value={"role": user.role.value, "customer_id": customer.id},
    )
    await db.commit()

    return await get_customer(db, customer.id)


def search_condition(search: str) -> ColumnElement[bool]:
    """Case-insensitive substring match on name/email, wildcards matched literally."""
    pattern = f"%{escape_like(search.lower())}%"
    return or_(
        func.lower(User.first_name).like(pattern, escape=LIKE_ESCAPE),
        func.lower(User.last_name).like(pattern, escape=LIKE_ESCAPE),
        func.lower(User.email).like(pattern, escape=LIKE_ESCAPE),
    )


async def list_customers(
    db: AsyncSession, *, page: int, per_page: int, search: str | None
) -> tuple[list[Customer], int]:
    stmt = select(Customer).join(User, Customer.user_id == User.id).options(
        contains_eager(Customer.user)
    )
    count_stmt = select(func.count(Customer.id)).join(User, Customer.user_id == User.id)

    if search:
        condition = search_condition(search)
        stmt = stmt.where(condition)
        count_stmt = count_stmt.where(condition)

    total = await db.scalar(count_stmt) or 0
    stmt = (
        stmt.order_by(Customer.created_at.desc(), Customer.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    result = await db.scalars(stmt)
    return list(result.all()), total


async def get_customer(db: AsyncSession, customer_id: uuid.UUID) -> Customer:
    customer = await db.scalar(
        select(Customer)
        .where(Customer.id == customer_id)
        .options(selectinload(Customer.user))
    )
    if customer is None:
        raise NotFoundError("Customer not found.", code="CUSTOMER_NOT_FOUND")
    return customer


async def get_customer_for_actor(
    db: AsyncSession, customer_id: uuid.UUID, actor: User
) -> Customer:
    """Resolve a customer for a ``/customers/{id}/...`` sub-resource read.

    Customers may only address their own record. They get 403 for any other
    id, whether or not it exists, so the route can't be used to probe ids.
    Staff get the record or 404; per-role rules stay in each module's service.
    """
    if actor.role == UserRole.customer:
        own = await db.scalar(select(Customer).where(Customer.user_id == actor.id))
        if own is None or own.id != customer_id:
            raise ForbiddenError("You can only view your own records.")
        return own
    return await get_customer(db, customer_id)


def customer_audit_scope(customer: Customer) -> ColumnElement[bool]:
    """Audit entries about a customer: their user record and everything they own."""
    cid = customer.id
    policy_ids = select(Policy.id).where(Policy.customer_id == cid)

    claim_ids = select(Claim.id).where(Claim.customer_id == cid)

    def owned_snapshot(snapshot) -> ColumnElement[bool]:
        kind = snapshot["owner_type"].astext
        owner = snapshot["owner_id"].astext
        # Compare as text so a malformed historical id cannot break the page.
        return or_(
            and_(kind == "customer", owner == str(cid)),
            *(
                and_(
                    kind == name,
                    owner.in_(select(cast(model.id, String)).where(model.customer_id == cid)),
                )
                for name, model in (("quote", Quote), ("policy", Policy), ("claim", Claim))
            ),
        )

    def entity(entity_type: str, ids) -> ColumnElement[bool]:
        return and_(AuditLog.entity_type == entity_type, AuditLog.entity_id.in_(ids))

    return or_(
        and_(AuditLog.entity_type == "user", AuditLog.entity_id == customer.user_id),
        and_(AuditLog.entity_type == "customer", AuditLog.entity_id == cid),
        entity("quote", select(Quote.id).where(Quote.customer_id == cid)),
        entity("policy", policy_ids),
        entity(
            "endorsement",
            select(Endorsement.id).where(Endorsement.policy_id.in_(policy_ids)),
        ),
        entity(
            "premium_schedule",
            select(PremiumSchedule.id).where(PremiumSchedule.policy_id.in_(policy_ids)),
        ),
        entity("claim", claim_ids),
        entity("claim_note", select(ClaimNote.id).where(ClaimNote.claim_id.in_(claim_ids))),
        entity("payment", select(Payment.id).where(Payment.customer_id == cid)),
        entity(
            "document",
            select(Document.id).where(
                document_service.customer_documents_condition(cid)
            ),
        ),
        and_(
            AuditLog.entity_type == "document",
            ~select(Document.id).where(Document.id == AuditLog.entity_id).exists(),
            or_(owned_snapshot(AuditLog.old_value), owned_snapshot(AuditLog.new_value)),
        ),
    )


async def get_customer_by_user(db: AsyncSession, user_id: uuid.UUID) -> Customer:
    customer = await db.scalar(
        select(Customer)
        .where(Customer.user_id == user_id)
        .options(selectinload(Customer.user))
    )
    if customer is None:
        raise NotFoundError("Customer profile not found.", code="CUSTOMER_NOT_FOUND")
    return customer


async def update_customer(
    db: AsyncSession,
    customer_id: uuid.UUID,
    payload: CustomerUpdate,
    *,
    actor: User | None = None,
) -> Customer:
    customer = await get_customer(db, customer_id)

    data = payload.model_dump(exclude_unset=True)
    data.pop("phone", None)
    changed_fields: set[str] = set()
    for field, value in data.items():
        if getattr(customer, field) != value:
            changed_fields.add(field)
        setattr(customer, field, value)
    if "phone" in payload.model_fields_set and customer.user is not None:
        old_phone = customer.user.phone
        verification_service.apply_phone_change(customer.user, payload.phone)
        if customer.user.phone != old_phone:
            changed_fields.add("phone")

    # Only fields whose value actually changed: the claim fraud score reads
    # these rows for "phone/address recently changed" (claim_service).
    changed = sorted(changed_fields)
    if changed:
        # Field names only, never values (address, DL number, DOB are PII).
        await audit_service.record(
            db,
            action="customer.updated",
            entity_type="customer",
            entity_id=customer.id,
            actor=actor,
            new_value={"fields": changed},
        )
    await db.commit()
    return await get_customer(db, customer_id)


async def deactivate_customer(
    db: AsyncSession, customer_id: uuid.UUID, *, actor: User | None = None
) -> None:
    customer = await get_customer(db, customer_id)
    if customer.user is not None:
        was_active = customer.user.is_active
        customer.user.is_active = False
        await audit_service.record(
            db,
            action="customer.deactivated",
            entity_type="customer",
            entity_id=customer.id,
            actor=actor,
            old_value={"is_active": was_active},
            new_value={"is_active": False},
        )
    await db.commit()
