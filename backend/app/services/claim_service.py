"""Claims lifecycle: submit, assign, investigate, adjudicate, pay, notes."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, ForbiddenError, NotFoundError
from app.models.audit import AuditLog
from app.models.billing import Payment
from app.models.claim import Claim, ClaimNote
from app.models.customer import Customer
from app.models.enums import (
    ClaimNoteType,
    ClaimStatus,
    ClaimType,
    NotificationType,
    PaymentStatus,
    PaymentType,
    PolicyStatus,
    PolicyType,
    UserRole,
)
from app.models.policy import Policy
from app.models.user import User
from app.schemas.claim import (
    ClaimApprove,
    ClaimCreate,
    ClaimListItem,
    ClaimNoteCreate,
    ClaimNoteRead,
    ClaimRead,
    ClaimReject,
    ClaimResolveDispute,
)
from app.services import audit_service, notification_service

LARGE_CLAIM_THRESHOLD = Decimal("10000")
FRAUD_FLAG_THRESHOLD = Decimal("0.7")
FRAUD_NOTE_PREFIX = "Fraud scoring signals: "
# specs.md §6.5 "Claimant phone/address recently changed": a change within this
# many days before the claim was submitted counts as recent (same window as the
# policy-inception signal).
CONTACT_CHANGE_WINDOW_DAYS = 30
_CONTACT_FIELDS = frozenset(
    {"phone", "address_line1", "address_line2", "city", "state", "zip", "country"}
)

_CLAIM_TYPES_BY_POLICY: dict[PolicyType, set[ClaimType]] = {
    PolicyType.auto: {
        ClaimType.auto_collision,
        ClaimType.auto_comprehensive,
        ClaimType.auto_liability,
    },
    PolicyType.home: {
        ClaimType.home_dwelling,
        ClaimType.home_personal_property,
        ClaimType.home_liability,
    },
    PolicyType.life: {ClaimType.life_death_benefit},
}

# Staff who may open any claim. Adjusters are deliberately absent: specs.md
# §10 "Authorization" limits them to claims assigned to them, the same scope
# ``list_claims`` applies to the claims list.
_UNSCOPED_CLAIM_VIEWERS = {
    UserRole.agent,
    UserRole.manager,
    UserRole.super_admin,
}


def build_claim_number(year: int, seq: int) -> str:
    return f"CLM-{year}-{seq:06d}"


def score_claim_fraud(
    *,
    policy_effective: date,
    incident_date: date,
    reported_date: date,
    estimated_damage: Decimal | None,
    prior_claims_12mo: int,
    contact_changed_recently: bool = False,
) -> tuple[Decimal, bool, list[str]]:
    """Rule-based fraud score in ``[0, 1]``. Returns (score, flag, signals).

    ``contact_changed_recently`` needs an audit-log lookup, so the synchronous
    score at submit leaves it ``False``; the ``score_claim_fraud`` worker task
    (``rescore_claim_fraud``) fills it in.
    """
    signals: list[str] = []
    score = Decimal("0")

    if (reported_date - policy_effective).days <= 30:
        score += Decimal("0.25")
        signals.append("Claim within 30 days of policy inception")
    if prior_claims_12mo > 2:
        score += Decimal("0.25")
        signals.append("More than two claims in the last 12 months")
    if (reported_date - incident_date).days > 14:
        score += Decimal("0.20")
        signals.append("Incident reported more than 14 days after occurrence")
    if estimated_damage is not None and estimated_damage >= Decimal("50000"):
        score += Decimal("0.20")
        signals.append("High estimated damage (≥ $50,000)")
    if contact_changed_recently:
        score += Decimal("0.15")
        signals.append(
            f"Claimant phone or address changed within {CONTACT_CHANGE_WINDOW_DAYS} "
            "days before the claim"
        )

    score = min(score, Decimal("1")).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    return score, score >= FRAUD_FLAG_THRESHOLD, signals


def _sees_fraud_result(viewer: User) -> bool:
    """Fraud scoring is for staff (specs §6.5), like the internal note behind it."""
    return viewer.role != UserRole.customer


def to_list_item(claim: Claim, viewer: User) -> ClaimListItem:
    item = ClaimListItem.model_validate(claim)
    if not _sees_fraud_result(viewer):
        item.fraud_flag = None
    return item


def to_read(
    claim: Claim, viewer: User, notes: list[ClaimNote] | None = None
) -> ClaimRead:
    show_fraud = _sees_fraud_result(viewer)
    return ClaimRead(
        id=claim.id,
        claim_number=claim.claim_number,
        policy_id=claim.policy_id,
        customer_id=claim.customer_id,
        claim_type=claim.claim_type,
        incident_date=claim.incident_date,
        reported_date=claim.reported_date,
        description=claim.description,
        incident_location=claim.incident_location,
        estimated_damage=claim.estimated_damage,
        approved_amount=claim.approved_amount,
        final_payout=claim.final_payout,
        status=claim.status,
        fraud_flag=claim.fraud_flag if show_fraud else None,
        fraud_score=claim.fraud_score if show_fraud else None,
        adjuster_id=claim.adjuster_id,
        created_at=claim.created_at,
        updated_at=claim.updated_at,
        notes=[ClaimNoteRead.model_validate(n) for n in (notes or [])],
    )


async def next_claim_number(db: AsyncSession) -> str:
    result = await db.execute(text("SELECT nextval('claim_number_seq')"))
    seq = int(result.scalar_one())
    return build_claim_number(datetime.now(UTC).year, seq)


async def get_claim(
    db: AsyncSession, claim_id: uuid.UUID, *, for_update: bool = False
) -> Claim:
    stmt = select(Claim).where(Claim.id == claim_id)
    if for_update:
        # Row lock held until the caller commits; populate_existing so a copy
        # already in the session is refreshed with the locked row's values.
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    claim = await db.scalar(stmt)
    if claim is None:
        raise NotFoundError("Claim not found.", code="CLAIM_NOT_FOUND")
    return claim


async def assert_claim_access(db: AsyncSession, claim: Claim, actor: User) -> None:
    """Can ``actor`` see ``claim`` at all? Mirrors the scope of ``list_claims``."""
    if actor.role in _UNSCOPED_CLAIM_VIEWERS:
        return
    if actor.role == UserRole.adjuster and claim.adjuster_id == actor.id:
        return
    if actor.role == UserRole.customer:
        customer = await db.scalar(select(Customer).where(Customer.user_id == actor.id))
        if customer is not None and customer.id == claim.customer_id:
            return
    raise ForbiddenError("You do not have access to this claim.")


async def get_claim_for(
    db: AsyncSession, claim_id: uuid.UUID, actor: User, *, for_update: bool = False
) -> Claim:
    """Load a claim and enforce ``assert_claim_access`` before anything else.

    Every claim-by-id read or write goes through here, so the scope check runs
    before status checks (a 409 would otherwise reveal another claim's status).
    ``for_update`` takes ``SELECT ... FOR UPDATE`` on the claim row (decisions).
    """
    claim = await get_claim(db, claim_id, for_update=for_update)
    await assert_claim_access(db, claim, actor)
    return claim


async def list_claims(
    db: AsyncSession,
    actor: User,
    *,
    page: int,
    per_page: int,
    status: ClaimStatus | None = None,
    claim_type: ClaimType | None = None,
    customer_id: uuid.UUID | None = None,
) -> tuple[list[Claim], int]:
    stmt = select(Claim)
    count_stmt = select(func.count(Claim.id))

    if actor.role == UserRole.customer:
        customer = await db.scalar(select(Customer).where(Customer.user_id == actor.id))
        if customer is None:
            return [], 0
        stmt = stmt.where(Claim.customer_id == customer.id)
        count_stmt = count_stmt.where(Claim.customer_id == customer.id)
    elif actor.role == UserRole.adjuster:
        stmt = stmt.where(Claim.adjuster_id == actor.id)
        count_stmt = count_stmt.where(Claim.adjuster_id == actor.id)

    if customer_id is not None:
        stmt = stmt.where(Claim.customer_id == customer_id)
        count_stmt = count_stmt.where(Claim.customer_id == customer_id)

    if status is not None:
        stmt = stmt.where(Claim.status == status)
        count_stmt = count_stmt.where(Claim.status == status)
    if claim_type is not None:
        stmt = stmt.where(Claim.claim_type == claim_type)
        count_stmt = count_stmt.where(Claim.claim_type == claim_type)

    total = await db.scalar(count_stmt) or 0
    stmt = (
        stmt.order_by(Claim.created_at.desc(), Claim.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    return list((await db.scalars(stmt)).all()), total


async def _prior_claims_count(
    db: AsyncSession, customer_id: uuid.UUID, since: date
) -> int:
    count = await db.scalar(
        select(func.count(Claim.id)).where(
            Claim.customer_id == customer_id,
            Claim.incident_date >= since,
        )
    )
    return int(count or 0)


async def _insert_note(db: AsyncSession, actor: User | None, note: ClaimNote) -> ClaimNote:
    note.id = uuid.uuid4()
    db.add(note)
    await audit_service.record(
        db,
        actor=actor,
        action="claim_note.created",
        entity_type="claim_note",
        entity_id=note.id,
        new_value={
            "claim_id": note.claim_id,
            "note_type": note.note_type.value,
            "is_visible_to_customer": note.is_visible_to_customer,
        },
    )
    return note


async def submit_claim(
    db: AsyncSession,
    actor: User,
    payload: ClaimCreate,
    *,
    created_id: uuid.UUID | None = None,
) -> Claim:
    policy = await db.scalar(select(Policy).where(Policy.id == payload.policy_id))
    if policy is None:
        raise NotFoundError("Policy not found.", code="POLICY_NOT_FOUND")
    if policy.status != PolicyStatus.active:
        raise AppError(
            "Claims can only be filed against active policies.",
            code="POLICY_NOT_ACTIVE",
            status_code=409,
        )

    if actor.role == UserRole.customer:
        customer = await db.scalar(select(Customer).where(Customer.user_id == actor.id))
        if customer is None or customer.id != policy.customer_id:
            raise ForbiddenError("You can only file claims on your own policies.")
    elif actor.role not in {UserRole.super_admin, UserRole.agent}:
        raise ForbiddenError("You cannot submit claims.")

    allowed = _CLAIM_TYPES_BY_POLICY[policy.policy_type]
    if payload.claim_type not in allowed:
        raise AppError(
            f"Claim type '{payload.claim_type}' is not valid for a "
            f"{policy.policy_type} policy.",
            code="INVALID_CLAIM_TYPE",
            status_code=422,
        )

    if payload.incident_date > date.today():
        raise AppError(
            "Incident date cannot be in the future.",
            code="INVALID_INCIDENT_DATE",
            status_code=422,
        )
    if payload.incident_date < policy.effective_date:
        raise AppError(
            "Incident date is before the policy effective date.",
            code="INCIDENT_BEFORE_COVERAGE",
            status_code=422,
        )
    if payload.incident_date > policy.expiration_date:
        # Nothing moves a policy out of "active" when its term ends, so the
        # status check above doesn't cover this.
        raise AppError(
            "Incident date is after the policy expiration date.",
            code="INCIDENT_AFTER_COVERAGE",
            status_code=422,
        )

    reported = date.today()
    # Score what the Numeric(12, 2) column will store, so the worker's re-score
    # (which reads the stored value) agrees with this one.
    estimated_damage = (
        payload.estimated_damage.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if payload.estimated_damage is not None
        else None
    )
    prior = await _prior_claims_count(
        db, policy.customer_id, reported - timedelta(days=365)
    )
    score, flagged, signals = score_claim_fraud(
        policy_effective=policy.effective_date,
        incident_date=payload.incident_date,
        reported_date=reported,
        estimated_damage=estimated_damage,
        prior_claims_12mo=prior,
    )

    claim = Claim(
        id=created_id or uuid.uuid4(),
        claim_number=await next_claim_number(db),
        policy_id=policy.id,
        customer_id=policy.customer_id,
        claim_type=payload.claim_type,
        incident_date=payload.incident_date,
        reported_date=reported,
        description=payload.description,
        incident_location=payload.incident_location,
        estimated_damage=estimated_damage,
        status=ClaimStatus.submitted,
        fraud_flag=flagged,
        fraud_score=score,
    )
    db.add(claim)
    await db.flush()
    await audit_service.record(
        db,
        actor=actor,
        action="claim.submitted",
        entity_type="claim",
        entity_id=claim.id,
        new_value={
            "status": claim.status.value,
            "claim_number": claim.claim_number,
            "claim_type": claim.claim_type.value,
        },
    )

    if signals:
        await _insert_note(
            db,
            None,
            ClaimNote(
                claim_id=claim.id,
                author_id=None,
                note_type=ClaimNoteType.system,
                body=FRAUD_NOTE_PREFIX + "; ".join(signals),
                is_visible_to_customer=False,
            ),
        )

    notif = await notification_service.notify_customer(
        db,
        claim.customer_id,
        notification_type=NotificationType.claim_submitted,
        title="Claim submitted",
        body=(
            f"We received claim {claim.claim_number}. An adjuster will review "
            f"it shortly."
        ),
        related_entity_type="claim",
        related_entity_id=claim.id,
    )
    await db.commit()
    await db.refresh(claim)
    if notif:
        notification_service.queue_email(notif.id)
    return claim


def contact_change_in_audit(rows: list[AuditLog]) -> bool:
    """True if any audit row records a real phone or address change.

    Reads ``customer.updated`` rows (field names only, see ``customer_service``)
    and ``user.phone_verified`` rows (masked old/new numbers). Verifying the
    number already on file, or adding a first number, is not a change.
    """
    for row in rows:
        if row.action == "customer.updated":
            fields = (row.new_value or {}).get("fields") or []
            if _CONTACT_FIELDS.intersection(fields):
                return True
        elif row.action == "user.phone_verified":
            old = (row.old_value or {}).get("phone")
            new = (row.new_value or {}).get("phone")
            if old and new and old != new:
                return True
    return False


async def _contact_changed_recently(
    db: AsyncSession, customer: Customer, *, until: datetime
) -> bool:
    since = until - timedelta(days=CONTACT_CHANGE_WINDOW_DAYS)
    rows = await db.stream_scalars(
        select(AuditLog).where(
            or_(
                and_(
                    AuditLog.entity_type == "customer",
                    AuditLog.entity_id == customer.id,
                    AuditLog.action == "customer.updated",
                ),
                and_(
                    AuditLog.entity_type == "user",
                    AuditLog.entity_id == customer.user_id,
                    AuditLog.action == "user.phone_verified",
                ),
            ),
            AuditLog.created_at >= since,
            AuditLog.created_at <= until,
        ).execution_options(yield_per=500)
    )
    try:
        async for batch in rows.partitions(500):
            if contact_change_in_audit(list(batch)):
                return True
        return False
    finally:
        await rows.close()


logger = logging.getLogger(__name__)

# Statuses where an adjuster has made (or the claim has moved past) a decision.
# The async re-score must not rewrite the fraud score/flag the decision was
# based on, so it skips claims in these states.
FRAUD_RESCORE_LOCKED_STATUSES = frozenset(
    {
        ClaimStatus.approved,
        ClaimStatus.rejected,
        ClaimStatus.disputed,
        ClaimStatus.paid,
        ClaimStatus.closed,
    }
)


@dataclass(frozen=True)
class FraudRescore:
    claim_number: str
    score: Decimal | None
    flagged: bool
    signals: list[str]
    changed: bool
    skipped: bool = False


async def rescore_claim_fraud(
    db: AsyncSession, claim_id: uuid.UUID
) -> FraudRescore | None:
    """Full rule-based fraud score for one claim (specs §6.5, §9 ``score_claim_fraud``).

    Runs in the worker after submit and replaces the provisional synchronous
    score. Idempotent: every input is fixed as of the claim's submission
    (claims filed before it, contact changes before it), so re-running gives the
    same result and only rewrites the score and the system signals note.
    """
    # Lock the row. Decisions (approve / reject / resolve_dispute) lock it too,
    # before their status check, so either the decision commits first and we
    # skip, or it waits for our commit and decides on the new score.
    claim = await db.scalar(select(Claim).where(Claim.id == claim_id).with_for_update())
    if claim is None:
        return None
    if claim.status in FRAUD_RESCORE_LOCKED_STATUSES:
        logger.info(
            "Fraud re-score skipped for %s: claim already %s",
            claim.claim_number,
            claim.status,
        )
        await db.commit()  # release the row lock
        return FraudRescore(
            claim_number=claim.claim_number,
            score=claim.fraud_score,
            flagged=claim.fraud_flag,
            signals=[],
            changed=False,
            skipped=True,
        )
    policy = await db.scalar(select(Policy).where(Policy.id == claim.policy_id))
    customer = await db.scalar(select(Customer).where(Customer.id == claim.customer_id))
    if policy is None or customer is None:
        return None

    submitted_at = claim.created_at
    prior = int(
        await db.scalar(
            select(func.count(Claim.id)).where(
                Claim.customer_id == claim.customer_id,
                Claim.id != claim.id,
                Claim.created_at < submitted_at,
                Claim.incident_date >= claim.reported_date - timedelta(days=365),
            )
        )
        or 0
    )
    contact_changed = await _contact_changed_recently(db, customer, until=submitted_at)
    score, flagged, signals = score_claim_fraud(
        policy_effective=policy.effective_date,
        incident_date=claim.incident_date,
        reported_date=claim.reported_date,
        estimated_damage=claim.estimated_damage,
        prior_claims_12mo=prior,
        contact_changed_recently=contact_changed,
    )

    old_score, old_flag = claim.fraud_score, claim.fraud_flag
    changed = old_score != score or old_flag != flagged
    claim.fraud_score = score
    claim.fraud_flag = flagged

    note = await db.scalar(
        select(ClaimNote)
        .where(
            ClaimNote.claim_id == claim.id,
            ClaimNote.author_id.is_(None),
            ClaimNote.note_type == ClaimNoteType.system,
            ClaimNote.body.startswith(FRAUD_NOTE_PREFIX),
        )
        .order_by(ClaimNote.created_at)
        .limit(1)
    )
    body = FRAUD_NOTE_PREFIX + ("; ".join(signals) if signals else "none")
    if note is not None:
        if note.body != body:
            previous = note.body.removeprefix(FRAUD_NOTE_PREFIX)
            old_count = 0 if previous in ("", "none") else len(previous.split("; "))
            note.body = body
            await audit_service.record(
                db,
                action="claim_note.updated",
                entity_type="claim_note",
                entity_id=note.id,
                old_value={"claim_id": claim.id, "signal_count": old_count},
                new_value={
                    "claim_id": claim.id,
                    "signal_count": len(signals),
                    "fields": ["body"],
                },
            )
    elif signals:
        await _insert_note(
            db,
            None,
            ClaimNote(
                claim_id=claim.id,
                author_id=None,
                note_type=ClaimNoteType.system,
                body=body,
                is_visible_to_customer=False,
            ),
        )

    if changed:
        await audit_service.record(
            db,
            action="claim.fraud_rescored",
            entity_type="claim",
            entity_id=claim.id,
            old_value={
                "fraud_score": str(old_score) if old_score is not None else None,
                "fraud_flag": old_flag,
            },
            new_value={"fraud_score": str(score), "fraud_flag": flagged},
        )
    await db.commit()
    return FraudRescore(
        claim_number=claim.claim_number,
        score=score,
        flagged=flagged,
        signals=signals,
        changed=changed,
    )


async def assign_claim(
    db: AsyncSession, claim_id: uuid.UUID, adjuster_id: uuid.UUID, actor: User
) -> Claim:
    claim = await get_claim(db, claim_id, for_update=True)
    if claim.status not in {ClaimStatus.submitted, ClaimStatus.assigned}:
        raise AppError(
            f"Cannot assign claim in status '{claim.status}'.",
            code="INVALID_CLAIM_STATUS",
            status_code=409,
        )
    adjuster = await db.scalar(select(User).where(User.id == adjuster_id))
    if adjuster is None or adjuster.role != UserRole.adjuster:
        raise AppError(
            "adjuster_id must reference an active adjuster user.",
            code="INVALID_ADJUSTER",
            status_code=422,
        )
    if not adjuster.is_active:
        raise AppError(
            "Adjuster account is inactive.",
            code="INVALID_ADJUSTER",
            status_code=422,
        )

    previous = {"status": claim.status.value, "adjuster_id": claim.adjuster_id}
    claim.adjuster_id = adjuster_id
    claim.status = ClaimStatus.assigned
    await audit_service.record(
        db,
        actor=actor,
        action="claim.assigned",
        entity_type="claim",
        entity_id=claim.id,
        old_value=previous,
        new_value={"status": claim.status.value, "adjuster_id": adjuster_id},
    )
    adjuster_notif = await notification_service.emit(
        db,
        user_id=adjuster_id,
        notification_type=NotificationType.claim_status_changed,
        title="Claim assigned to you",
        body=f"Claim {claim.claim_number} has been assigned for your review.",
        related_entity_type="claim",
        related_entity_id=claim.id,
    )
    await db.commit()
    await db.refresh(claim)
    notification_service.queue_email(adjuster_notif.id)
    return claim


async def _change_status(
    db: AsyncSession, claim: Claim, actor: User, status: ClaimStatus
) -> None:
    previous = claim.status
    claim.status = status
    await audit_service.record(
        db,
        actor=actor,
        action=f"claim.{status.value}",
        entity_type="claim",
        entity_id=claim.id,
        old_value={"status": previous.value},
        new_value={"status": status.value},
    )


async def start_investigation(db: AsyncSession, claim_id: uuid.UUID, actor: User) -> Claim:
    claim = await get_claim_for(db, claim_id, actor, for_update=True)
    if claim.status not in {
        ClaimStatus.assigned,
        ClaimStatus.info_requested,
    }:
        raise AppError(
            f"Cannot investigate claim in status '{claim.status}'.",
            code="INVALID_CLAIM_STATUS",
            status_code=409,
        )
    _assert_adjuster_or_manager(claim, actor)
    await _change_status(db, claim, actor, ClaimStatus.investigating)
    await db.commit()
    await db.refresh(claim)
    return claim


def _assert_adjuster_or_manager(claim: Claim, actor: User) -> None:
    if actor.role in {UserRole.manager, UserRole.super_admin}:
        return
    if actor.role == UserRole.adjuster and claim.adjuster_id == actor.id:
        return
    raise ForbiddenError("Only the assigned adjuster or a manager can perform this action.")


async def request_info(
    db: AsyncSession, claim_id: uuid.UUID, actor: User, message: str
) -> Claim:
    claim = await get_claim_for(db, claim_id, actor, for_update=True)
    if claim.status not in {ClaimStatus.investigating, ClaimStatus.assigned}:
        raise AppError(
            f"Cannot request info for claim in status '{claim.status}'.",
            code="INVALID_CLAIM_STATUS",
            status_code=409,
        )
    _assert_adjuster_or_manager(claim, actor)
    await _change_status(db, claim, actor, ClaimStatus.info_requested)
    await _insert_note(
        db,
        actor,
        ClaimNote(
            claim_id=claim.id,
            author_id=actor.id,
            note_type=ClaimNoteType.customer_facing,
            body=message,
            is_visible_to_customer=True,
        ),
    )
    notif = await notification_service.notify_customer(
        db,
        claim.customer_id,
        notification_type=NotificationType.claim_status_changed,
        title="More information needed",
        body=f"Regarding claim {claim.claim_number}: {message}",
        related_entity_type="claim",
        related_entity_id=claim.id,
    )
    await db.commit()
    await db.refresh(claim)
    if notif:
        notification_service.queue_email(notif.id)
    return claim


async def approve_claim(
    db: AsyncSession, claim_id: uuid.UUID, actor: User, payload: ClaimApprove
) -> tuple[Claim, uuid.UUID]:
    # Lock before the status check: a fraud re-score in flight either finishes
    # first (we decide on its score) or sees our decided status and skips.
    claim = await get_claim_for(db, claim_id, actor, for_update=True)
    if claim.status not in {
        ClaimStatus.investigating,
        ClaimStatus.info_requested,
        ClaimStatus.assigned,
    }:
        raise AppError(
            f"Cannot approve claim in status '{claim.status}'.",
            code="INVALID_CLAIM_STATUS",
            status_code=409,
        )
    _assert_adjuster_or_manager(claim, actor)

    if payload.approved_amount > LARGE_CLAIM_THRESHOLD and actor.role not in {
        UserRole.manager,
        UserRole.super_admin,
    }:
        raise ForbiddenError(
            f"Claims over ${LARGE_CLAIM_THRESHOLD} require manager approval."
        )

    old_status = claim.status.value
    claim.approved_amount = payload.approved_amount
    claim.status = ClaimStatus.approved
    event = await audit_service.record(
        db,
        action="claim.approved",
        entity_type="claim",
        entity_id=claim.id,
        actor=actor,
        old_value={"status": old_status},
        new_value={
            "status": ClaimStatus.approved.value,
            "approved_amount": str(payload.approved_amount),
        },
    )
    notif = await notification_service.notify_customer(
        db,
        claim.customer_id,
        notification_type=NotificationType.claim_approved,
        title="Claim approved",
        body=(
            f"Claim {claim.claim_number} has been approved for "
            f"${payload.approved_amount:,.2f}."
        ),
        related_entity_type="claim",
        related_entity_id=claim.id,
    )
    await db.commit()
    await db.refresh(claim)
    if notif:
        notification_service.queue_email(notif.id)
    return claim, event.id


async def reject_claim(
    db: AsyncSession, claim_id: uuid.UUID, actor: User, payload: ClaimReject
) -> tuple[Claim, uuid.UUID]:
    # Lock before the status check: a fraud re-score in flight either finishes
    # first (we decide on its score) or sees our decided status and skips.
    claim = await get_claim_for(db, claim_id, actor, for_update=True)
    if claim.status not in {
        ClaimStatus.investigating,
        ClaimStatus.info_requested,
        ClaimStatus.assigned,
    }:
        raise AppError(
            f"Cannot reject claim in status '{claim.status}'.",
            code="INVALID_CLAIM_STATUS",
            status_code=409,
        )
    _assert_adjuster_or_manager(claim, actor)
    old_status = claim.status.value
    claim.status = ClaimStatus.rejected
    await _insert_note(
        db,
        actor,
        ClaimNote(
            claim_id=claim.id,
            author_id=actor.id,
            note_type=ClaimNoteType.customer_facing,
            body=f"Claim rejected: {payload.reason}",
            is_visible_to_customer=True,
        ),
    )
    event = await audit_service.record(
        db,
        action="claim.rejected",
        entity_type="claim",
        entity_id=claim.id,
        actor=actor,
        old_value={"status": old_status},
        new_value={"status": ClaimStatus.rejected.value, "reason": payload.reason},
    )
    notif = await notification_service.notify_customer(
        db,
        claim.customer_id,
        notification_type=NotificationType.claim_rejected,
        title="Claim decision",
        body=(
            f"Claim {claim.claim_number} was not approved. Reason: {payload.reason}"
        ),
        related_entity_type="claim",
        related_entity_id=claim.id,
    )
    await db.commit()
    await db.refresh(claim)
    if notif:
        notification_service.queue_email(notif.id)
    return claim, event.id


async def dispute_claim(
    db: AsyncSession, claim_id: uuid.UUID, actor: User, reason: str
) -> Claim:
    claim = await get_claim_for(db, claim_id, actor, for_update=True)
    if actor.role != UserRole.customer and actor.role != UserRole.super_admin:
        raise ForbiddenError("Only the customer can dispute a rejection.")
    if claim.status != ClaimStatus.rejected:
        raise AppError(
            "Only rejected claims can be disputed.",
            code="INVALID_CLAIM_STATUS",
            status_code=409,
        )
    await _change_status(db, claim, actor, ClaimStatus.disputed)
    await _insert_note(
        db,
        actor,
        ClaimNote(
            claim_id=claim.id,
            author_id=actor.id,
            note_type=ClaimNoteType.customer_facing,
            body=f"Customer dispute: {reason}",
            is_visible_to_customer=True,
        ),
    )
    emails = await notification_service.notify_staff(
        db,
        assigned_id=claim.adjuster_id,
        assigned_role=UserRole.adjuster,
        include_manager=True,
        notification_type=NotificationType.claim_status_changed,
        title="Claim disputed",
        body=f"The customer disputed the decision on {claim.claim_number}.",
        related_entity_type="claim",
        related_entity_id=claim.id,
    )
    await db.commit()
    await db.refresh(claim)
    for nid in emails:
        notification_service.queue_email(nid)
    return claim


async def resolve_dispute(
    db: AsyncSession,
    claim_id: uuid.UUID,
    actor: User,
    payload: ClaimResolveDispute,
) -> tuple[Claim, uuid.UUID]:
    # Lock before the status check: a fraud re-score in flight either finishes
    # first (we decide on its score) or sees our decided status and skips.
    claim = await get_claim_for(db, claim_id, actor, for_update=True)
    if claim.status != ClaimStatus.disputed:
        raise AppError(
            "Claim is not in disputed status.",
            code="INVALID_CLAIM_STATUS",
            status_code=409,
        )
    old_status = claim.status.value
    new_value: dict[str, str]
    if payload.uphold_rejection:
        claim.status = ClaimStatus.rejected
        body = "Manager upheld the rejection."
        new_value = {"status": ClaimStatus.rejected.value, "outcome": "upheld"}
    else:
        if payload.approved_amount is None:
            raise AppError(
                "approved_amount is required when overturning a rejection.",
                code="AMOUNT_REQUIRED",
                status_code=422,
            )
        claim.approved_amount = payload.approved_amount
        claim.status = ClaimStatus.approved
        body = (
            f"Manager overturned rejection; approved amount "
            f"${payload.approved_amount}."
        )
        new_value = {
            "status": ClaimStatus.approved.value,
            "outcome": "overturned",
            "approved_amount": str(payload.approved_amount),
        }
    # specs.md §6.5: all dispute decisions are logged in the audit trail.
    event = await audit_service.record(
        db,
        action="claim.dispute_resolved",
        entity_type="claim",
        entity_id=claim.id,
        actor=actor,
        old_value={"status": old_status},
        new_value=new_value,
    )
    await _insert_note(
        db,
        actor,
        ClaimNote(
            claim_id=claim.id,
            author_id=actor.id,
            note_type=ClaimNoteType.system,
            body=body,
            is_visible_to_customer=True,
        ),
    )
    notif_type = (
        NotificationType.claim_rejected
        if payload.uphold_rejection
        else NotificationType.claim_approved
    )
    notif = await notification_service.notify_customer(
        db,
        claim.customer_id,
        notification_type=notif_type,
        title="Dispute resolved",
        body=f"Claim {claim.claim_number}: {body}",
        related_entity_type="claim",
        related_entity_id=claim.id,
    )
    await db.commit()
    await db.refresh(claim)
    if notif:
        notification_service.queue_email(notif.id)
    return claim, event.id


async def pay_claim(db: AsyncSession, claim_id: uuid.UUID, actor: User) -> Claim:
    claim = await get_claim_for(db, claim_id, actor, for_update=True)
    if claim.status != ClaimStatus.approved:
        raise AppError(
            "Only approved claims can be paid.",
            code="INVALID_CLAIM_STATUS",
            status_code=409,
        )
    if claim.approved_amount is None:
        raise AppError("Claim has no approved amount.", code="AMOUNT_REQUIRED")

    old_status = claim.status.value
    claim.final_payout = claim.approved_amount
    claim.status = ClaimStatus.paid
    await audit_service.record(
        db,
        action="claim.paid",
        entity_type="claim",
        entity_id=claim.id,
        actor=actor,
        old_value={"status": old_status},
        new_value={
            "status": ClaimStatus.paid.value,
            "final_payout": str(claim.approved_amount),
            "reference_number": f"PAY-{claim.claim_number}",
        },
    )
    payment = Payment(
        id=uuid.uuid4(),
        claim_id=claim.id,
        customer_id=claim.customer_id,
        payment_type=PaymentType.claim_payout,
        amount=claim.approved_amount,
        status=PaymentStatus.completed,
        processed_at=datetime.now(UTC),
        notes=f"Payout for {claim.claim_number}",
        created_by=actor.id,
        reference_number=f"PAY-{claim.claim_number}",
    )
    db.add(payment)
    await audit_service.record(
        db,
        actor=actor,
        action="payment.recorded",
        entity_type="payment",
        entity_id=payment.id,
        new_value={
            "claim_id": claim.id,
            "payment_type": payment.payment_type.value,
            "status": payment.status.value,
            "amount": str(payment.amount),
        },
    )
    await _insert_note(
        db,
        actor,
        ClaimNote(
            claim_id=claim.id,
            author_id=actor.id,
            note_type=ClaimNoteType.system,
            body=f"Payout of ${claim.approved_amount} recorded.",
            is_visible_to_customer=True,
        ),
    )
    notif = await notification_service.notify_customer(
        db,
        claim.customer_id,
        notification_type=NotificationType.claim_status_changed,
        title="Claim payout issued",
        body=(
            f"A payout of ${claim.approved_amount:,.2f} has been recorded for "
            f"claim {claim.claim_number}."
        ),
        related_entity_type="claim",
        related_entity_id=claim.id,
    )
    await db.commit()
    await db.refresh(claim)
    if notif:
        notification_service.queue_email(notif.id)
    return claim


async def close_claim(db: AsyncSession, claim_id: uuid.UUID, actor: User) -> Claim:
    claim = await get_claim_for(db, claim_id, actor, for_update=True)
    if claim.status not in {ClaimStatus.paid, ClaimStatus.rejected}:
        raise AppError(
            "Only paid or finally rejected claims can be closed.",
            code="INVALID_CLAIM_STATUS",
            status_code=409,
        )
    await _change_status(db, claim, actor, ClaimStatus.closed)
    await db.commit()
    await db.refresh(claim)
    return claim


async def list_notes(
    db: AsyncSession, claim: Claim, actor: User
) -> list[ClaimNote]:
    stmt = select(ClaimNote).where(ClaimNote.claim_id == claim.id)
    if actor.role == UserRole.customer:
        stmt = stmt.where(ClaimNote.is_visible_to_customer.is_(True))
    stmt = stmt.order_by(ClaimNote.created_at.asc())
    return list((await db.scalars(stmt)).all())


async def add_note(
    db: AsyncSession, claim_id: uuid.UUID, actor: User, payload: ClaimNoteCreate
) -> ClaimNote:
    # Locked because an investigation note also moves the status: a decision
    # committed since an unlocked read would be overwritten.
    claim = await get_claim_for(db, claim_id, actor, for_update=True)
    _assert_adjuster_or_manager(claim, actor)
    visible = payload.is_visible_to_customer or payload.note_type in {
        ClaimNoteType.customer_facing,
    }
    note = ClaimNote(
        claim_id=claim.id,
        author_id=actor.id,
        note_type=payload.note_type,
        body=payload.body,
        is_visible_to_customer=visible,
    )
    await _insert_note(db, actor, note)
    if (
        claim.status == ClaimStatus.assigned
        and payload.note_type == ClaimNoteType.investigation
    ):
        await _change_status(db, claim, actor, ClaimStatus.investigating)
    await db.commit()
    await db.refresh(note)
    return note
