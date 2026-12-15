"""Customer management endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    AGENT_AND_UP,
    MANAGER_AND_UP,
    get_current_user,
    require_roles,
)
from app.api.openapi_docs import error_responses
from app.core.database import get_db
from app.models.enums import (
    ClaimStatus,
    ClaimType,
    DocumentType,
    PaymentStatus,
    PaymentType,
    PolicyStatus,
    PolicyType,
    UserRole,
)
from app.models.user import User
from app.schemas.audit import AuditLogRead
from app.schemas.claim import ClaimListItem
from app.schemas.common import Envelope, Meta, ok
from app.schemas.customer import (
    CustomerCreate,
    CustomerListItem,
    CustomerRead,
    CustomerUpdate,
)
from app.schemas.document import DocumentRead
from app.schemas.payment import PaymentRead
from app.schemas.policy import PolicyListItem
from app.services import (
    audit_service,
    claim_service,
    customer_service,
    document_service,
    payment_service,
    policy_service,
)

router = APIRouter(prefix="/customers", tags=["customers"])

# specs.md §7: the customer sub-resource lists are "min role Agent". Customers
# keep access to their own id (enforced by ``get_customer_for_actor``).
# Adjusters are left out: they work claims through ``/claims`` (assigned only)
# and must not see quote documents or probe customer ids from here.
CUSTOMER_OR_AGENT_AND_UP = (UserRole.customer, *AGENT_AND_UP)
# Upper bound on ``page`` so a huge value can't become a huge OFFSET.
MAX_PAGE = 10_000


@router.get(
    "/me",
    response_model=Envelope[CustomerRead],
    summary="Get my customer profile",
    description="For the signed-in customer.",
    responses=error_responses(401, 403, 404),
)
async def get_my_profile(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    customer = await customer_service.get_customer_by_user(db, current_user.id)
    return ok(customer_service.to_read(customer))


@router.patch(
    "/me",
    response_model=Envelope[CustomerRead],
    summary="Update my customer profile",
    description="For the signed-in customer.",
    responses=error_responses(401, 403, 404, 422),
)
async def update_my_profile(
    payload: CustomerUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    customer = await customer_service.get_customer_by_user(db, current_user.id)
    updated = await customer_service.update_customer(
        db, customer.id, payload, actor=current_user
    )
    return ok(customer_service.to_read(updated))


@router.get(
    "",
    response_model=Envelope[list[CustomerListItem]],
    summary="List customers",
    description="Agent and up. `search` matches name or email (case-insensitive substring).",
    responses=error_responses(401, 403, 422),
)
async def list_customers(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    search: str | None = Query(None, max_length=100),
    _: User = Depends(require_roles(*AGENT_AND_UP)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    customers, total = await customer_service.list_customers(
        db, page=page, per_page=per_page, search=search
    )
    # Name/email live on the related user record, so build list items explicitly.
    enriched = [
        CustomerListItem(
            id=c.id,
            first_name=c.user.first_name if c.user else None,
            last_name=c.user.last_name if c.user else None,
            email=c.user.email if c.user else None,
            city=c.city,
            state=c.state,
            risk_tier=c.risk_tier,
            created_at=c.created_at,
        )
        for c in customers
    ]
    return ok(enriched, meta=Meta(page=page, per_page=per_page, total=total))


@router.post(
    "",
    response_model=Envelope[CustomerRead],
    status_code=status.HTTP_201_CREATED,
    summary="Create a customer",
    description="Agent and up. Creates the login and profile together.",
    responses=error_responses(401, 403, 409, 422),
)
async def create_customer(
    payload: CustomerCreate,
    current_user: User = Depends(require_roles(*AGENT_AND_UP)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    customer = await customer_service.create_customer(db, payload, actor=current_user)
    return ok(customer_service.to_read(customer))


@router.get(
    "/{customer_id}",
    response_model=Envelope[CustomerRead],
    summary="Get a customer",
    description="Agent and up.",
    responses=error_responses(401, 403, 404, 422),
)
async def get_customer(
    customer_id: uuid.UUID,
    _: User = Depends(require_roles(*AGENT_AND_UP)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    customer = await customer_service.get_customer(db, customer_id)
    return ok(customer_service.to_read(customer))


@router.patch(
    "/{customer_id}",
    response_model=Envelope[CustomerRead],
    summary="Update a customer",
    description="Agent and up.",
    responses=error_responses(401, 403, 404, 422),
)
async def update_customer(
    customer_id: uuid.UUID,
    payload: CustomerUpdate,
    current_user: User = Depends(require_roles(*AGENT_AND_UP)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    customer = await customer_service.update_customer(
        db, customer_id, payload, actor=current_user
    )
    return ok(customer_service.to_read(customer))


@router.delete(
    "/{customer_id}",
    response_model=Envelope[dict],
    summary="Deactivate a customer",
    description="Manager and up. Soft delete: the account is disabled, not removed.",
    responses=error_responses(401, 403, 404, 422),
)
async def deactivate_customer(
    customer_id: uuid.UUID,
    current_user: User = Depends(require_roles(*MANAGER_AND_UP)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await customer_service.deactivate_customer(db, customer_id, actor=current_user)
    return ok({"message": "Customer deactivated."})


# --------------------------------------------------------------------------- #
# Sub-resources: /customers/{id}/policies|claims|payments|documents|audit
#
# Each one resolves the customer with ``get_customer_for_actor`` (a customer may
# only address their own id; staff get 404 for an unknown id) and then reuses
# the owning module's list service with the caller as actor, so per-role rules
# stay where they already live. Policies/claims/documents are customer (own) or
# Agent+; payments use the payment module's gate (no adjusters); audit history
# is Manager+ as for ``/audit``.
# --------------------------------------------------------------------------- #
@router.get(
    "/{customer_id}/policies",
    response_model=Envelope[list[PolicyListItem]],
    summary="List a customer's policies",
    responses=error_responses(401, 403, 404, 422),
)
async def list_customer_policies(
    customer_id: uuid.UUID,
    page: int = Query(1, ge=1, le=MAX_PAGE),
    per_page: int = Query(20, ge=1, le=100),
    status_filter: PolicyStatus | None = Query(None, alias="status"),
    policy_type: PolicyType | None = Query(None),
    current_user: User = Depends(require_roles(*CUSTOMER_OR_AGENT_AND_UP)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    customer = await customer_service.get_customer_for_actor(
        db, customer_id, current_user
    )
    policies, total = await policy_service.list_policies(
        db,
        current_user,
        page=page,
        per_page=per_page,
        status=status_filter,
        policy_type=policy_type,
        customer_id=customer.id,
    )
    return ok(
        [policy_service.to_list_item(p) for p in policies],
        meta=Meta(page=page, per_page=per_page, total=total),
    )


@router.get(
    "/{customer_id}/claims",
    response_model=Envelope[list[ClaimListItem]],
    summary="List a customer's claims",
    responses=error_responses(401, 403, 404, 422),
)
async def list_customer_claims(
    customer_id: uuid.UUID,
    page: int = Query(1, ge=1, le=MAX_PAGE),
    per_page: int = Query(20, ge=1, le=100),
    status_filter: ClaimStatus | None = Query(None, alias="status"),
    claim_type: ClaimType | None = Query(None),
    current_user: User = Depends(require_roles(*CUSTOMER_OR_AGENT_AND_UP)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    customer = await customer_service.get_customer_for_actor(
        db, customer_id, current_user
    )
    claims, total = await claim_service.list_claims(
        db,
        current_user,
        page=page,
        per_page=per_page,
        status=status_filter,
        claim_type=claim_type,
        customer_id=customer.id,
    )
    return ok(
        [claim_service.to_list_item(c, current_user) for c in claims],
        meta=Meta(page=page, per_page=per_page, total=total),
    )


@router.get(
    "/{customer_id}/payments",
    response_model=Envelope[list[PaymentRead]],
    summary="List a customer's payments",
    responses=error_responses(401, 403, 404, 422),
)
async def list_customer_payments(
    customer_id: uuid.UUID,
    payment_type: PaymentType | None = Query(None),
    payment_status: PaymentStatus | None = Query(None, alias="status"),
    page: int = Query(1, ge=1, le=MAX_PAGE),
    per_page: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await payment_service.assert_can_view_payments(db, current_user)
    customer = await customer_service.get_customer_for_actor(
        db, customer_id, current_user
    )
    payments, total = await payment_service.list_payments(
        db,
        current_user,
        customer_id=customer.id,
        payment_type=payment_type,
        status=payment_status,
        limit=per_page,
        offset=(page - 1) * per_page,
    )
    return ok(payments, meta=Meta(page=page, per_page=per_page, total=total))


@router.get(
    "/{customer_id}/documents",
    response_model=Envelope[list[DocumentRead]],
    summary="List a customer's documents",
    responses=error_responses(401, 403, 404, 422),
)
async def list_customer_documents(
    customer_id: uuid.UUID,
    document_type: DocumentType | None = Query(None),
    page: int = Query(1, ge=1, le=MAX_PAGE),
    per_page: int = Query(50, ge=1, le=200),
    current_user: User = Depends(require_roles(*CUSTOMER_OR_AGENT_AND_UP)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Documents on the customer and on their quotes, policies, and claims."""
    customer = await customer_service.get_customer_for_actor(
        db, customer_id, current_user
    )
    documents, total = await document_service.list_customer_documents(
        db,
        current_user,
        customer.id,
        document_type=document_type,
        page=page,
        per_page=per_page,
    )
    return ok(
        [DocumentRead.model_validate(d) for d in documents],
        meta=Meta(page=page, per_page=per_page, total=total),
    )


@router.get(
    "/{customer_id}/audit",
    response_model=Envelope[list[AuditLogRead]],
    summary="List a customer's audit trail",
    responses=error_responses(401, 403, 404, 422),
)
async def list_customer_audit(
    customer_id: uuid.UUID,
    action: str | None = Query(
        None, max_length=100, description="Exact verb or prefix, e.g. claim."
    ),
    date_from: datetime | None = Query(None),
    date_to: datetime | None = Query(None),
    page: int = Query(1, ge=1, le=MAX_PAGE),
    per_page: int = Query(50, ge=1, le=200),
    current_user: User = Depends(require_roles(*MANAGER_AND_UP)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Audit entries for the customer's user record and everything they own."""
    customer = await customer_service.get_customer_for_actor(
        db, customer_id, current_user
    )
    items, total = await audit_service.list_logs(
        db,
        action=action,
        date_from=date_from,
        date_to=date_to,
        page=page,
        per_page=per_page,
        scope=customer_service.customer_audit_scope(customer),
    )
    return ok(items, meta=Meta(page=page, per_page=per_page, total=total))
