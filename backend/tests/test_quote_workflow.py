"""Quote lifecycle (specs.md §6.3): create and rate, edit a draft, submit,
approve or reject, plus listing and access.

Runs against ``MemoryDB`` so customer lookups and list filters evaluate real
WHERE clauses. Notifications are captured instead of written.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.exceptions import AppError, ForbiddenError, NotFoundError
from app.models.audit import AuditLog
from app.models.customer import Customer
from app.models.enums import (
    NotificationType,
    PolicyType,
    QuoteStatus,
    RiskTier,
    UserRole,
)
from app.models.quote import Quote
from app.models.user import User
from app.schemas.quote import (
    AutoDetailsCreate,
    HomeDetailsCreate,
    LifeDetailsCreate,
    QuoteCreate,
    QuoteUpdate,
)
from app.services import notification_service, quote_service
from app.services.rating import AutoRatingInput, HomeRatingInput, LifeRatingInput
from tests.memory_db import MemoryDB
from tests.test_claim_access import make_user

TODAY = datetime.now(UTC).date()


class Notices:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.queued: list[uuid.UUID] = []
        self.commits_at_queue: list[int] = []
        self.db: MemoryDB | None = None
        self.no_user = False

    async def notify_customer(self, _db, customer_id, **kw):
        if self.no_user:
            return None
        note = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4())
        self.sent.append({"customer_id": customer_id, "id": note.id, **kw})
        return note

    def queue(self, nid: uuid.UUID) -> None:
        self.queued.append(nid)
        self.commits_at_queue.append(self.db.commits if self.db else -1)


@pytest.fixture(autouse=True)
def notices(monkeypatch: pytest.MonkeyPatch) -> Notices:
    box = Notices()
    monkeypatch.setattr(notification_service, "notify_customer", box.notify_customer)
    monkeypatch.setattr(notification_service, "queue_email", box.queue)
    return box


# --------------------------------------------------------------------------- #
# builders                                                                     #
# --------------------------------------------------------------------------- #
def auto_rating(**kw) -> AutoRatingInput:
    base = dict(state="OH", driver_age=40, vehicle_year=2018)
    base.update(kw)
    return AutoRatingInput(**base)


def auto_details(**kw) -> AutoDetailsCreate:
    base = dict(vin="1HGCM82633A004352", make="Honda", model="Accord", year=2018)
    base.update(kw)
    return AutoDetailsCreate(**base)


def home_rating(**kw) -> HomeRatingInput:
    base = dict(
        state="OH", dwelling_coverage=Decimal("300000"), year_built=2010, roof_year=2015
    )
    base.update(kw)
    return HomeRatingInput(**base)


def home_details(**kw) -> HomeDetailsCreate:
    base = dict(
        property_address_line1="1 Main St",
        city="Columbus",
        state="OH",
        zip="43004",
        year_built=2010,
        roof_year=2015,
        dwelling_coverage=Decimal("300000"),
    )
    base.update(kw)
    return HomeDetailsCreate(**base)


def life_rating(**kw) -> LifeRatingInput:
    base = dict(age=35, coverage_amount=Decimal("500000"))
    base.update(kw)
    return LifeRatingInput(**base)


def life_details(**kw) -> LifeDetailsCreate:
    base = dict(coverage_amount=Decimal("500000"))
    base.update(kw)
    return LifeDetailsCreate(**base)


def auto_payload(customer_id: uuid.UUID | None = None, **rating) -> QuoteCreate:
    return QuoteCreate(
        customer_id=customer_id,
        policy_type=PolicyType.auto,
        effective_date=TODAY + timedelta(days=7),
        notes="first quote",
        auto_rating=auto_rating(**rating),
        auto_details=auto_details(),
    )


def make_customer(user: User | None = None, risk_tier: RiskTier | None = None) -> Customer:
    return Customer(
        id=uuid.uuid4(),
        user_id=(user.id if user else uuid.uuid4()),
        date_of_birth=date(1985, 1, 1),
        risk_tier=risk_tier,
    )


def make_quote(
    status: QuoteStatus = QuoteStatus.pending_review,
    *,
    customer_id: uuid.UUID | None = None,
    premium: Decimal = Decimal("1200.00"),
    policy_type: PolicyType = PolicyType.auto,
    expiry: date | None = None,
    created_at: datetime | None = None,
) -> Quote:
    return Quote(
        id=uuid.uuid4(),
        customer_id=customer_id or uuid.uuid4(),
        policy_type=policy_type,
        status=status,
        quoted_premium=premium,
        monthly_premium=(premium / 12).quantize(Decimal("0.01")),
        risk_tier=RiskTier.standard,
        rating_inputs=auto_rating().model_dump(mode="json"),
        policy_details=auto_details().model_dump(mode="json"),
        effective_date=TODAY + timedelta(days=7),
        expiry_date=expiry or TODAY + timedelta(days=20),
        notes=None,
        created_at=created_at or datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


# --------------------------------------------------------------------------- #
# create_quote                                                                 #
# --------------------------------------------------------------------------- #
async def test_customer_quote_is_for_their_own_profile_and_has_no_agent() -> None:
    user = make_user(UserRole.customer)
    cust = make_customer(user)
    db = MemoryDB(cust)
    quote = await quote_service.create_quote(db, user, auto_payload())
    assert quote.customer_id == cust.id
    assert quote.agent_id is None
    assert quote.status == QuoteStatus.draft
    assert quote.expiry_date == TODAY + timedelta(days=quote_service.QUOTE_VALIDITY_DAYS)
    assert quote.quoted_premium and quote.quoted_premium > 0
    assert quote.monthly_premium and quote.monthly_premium > 0
    assert quote.rating_inputs and quote.rating_inputs["state"] == "OH"
    assert quote.rating_factors and isinstance(quote.rating_factors, list)
    assert quote.policy_details and quote.policy_details["vin"] == "1HGCM82633A004352"
    assert quote.decline_reasons is None
    assert db.commits == 1 and db.added_of(Quote) == [quote]


async def test_customer_may_name_their_own_customer_id() -> None:
    user = make_user(UserRole.customer)
    cust = make_customer(user)
    quote = await quote_service.create_quote(MemoryDB(cust), user, auto_payload(cust.id))
    assert quote.customer_id == cust.id


async def test_customer_cannot_quote_for_someone_else() -> None:
    user = make_user(UserRole.customer)
    mine, other = make_customer(user), make_customer()
    db = MemoryDB(mine, other)
    with pytest.raises(ForbiddenError):
        await quote_service.create_quote(db, user, auto_payload(other.id))
    assert db.commits == 0 and db.added_of(Quote) == []


async def test_customer_without_profile_is_404() -> None:
    with pytest.raises(NotFoundError) as exc:
        await quote_service.create_quote(
            MemoryDB(), make_user(UserRole.customer), auto_payload()
        )
    assert exc.value.code == "CUSTOMER_NOT_FOUND"


async def test_staff_must_name_a_customer() -> None:
    with pytest.raises(AppError) as exc:
        await quote_service.create_quote(MemoryDB(), make_user(UserRole.agent), auto_payload())
    assert exc.value.code == "CUSTOMER_REQUIRED"


async def test_staff_quote_for_unknown_customer_is_404() -> None:
    with pytest.raises(NotFoundError) as exc:
        await quote_service.create_quote(
            MemoryDB(), make_user(UserRole.agent), auto_payload(uuid.uuid4())
        )
    assert exc.value.code == "CUSTOMER_NOT_FOUND"


async def test_staff_quote_records_the_agent() -> None:
    agent = make_user(UserRole.agent)
    cust = make_customer()
    quote = await quote_service.create_quote(MemoryDB(cust), agent, auto_payload(cust.id))
    assert quote.agent_id == agent.id and quote.customer_id == cust.id


async def test_declined_customer_cannot_be_quoted() -> None:
    cust = make_customer(risk_tier=RiskTier.declined)
    db = MemoryDB(cust)
    with pytest.raises(AppError) as exc:
        await quote_service.create_quote(db, make_user(UserRole.agent), auto_payload(cust.id))
    assert exc.value.code == "CUSTOMER_DECLINED" and exc.value.status_code == 422
    assert db.added_of(Quote) == []


async def test_hard_decline_rule_saves_a_rejected_quote_with_reasons() -> None:
    cust = make_customer()
    quote = await quote_service.create_quote(
        MemoryDB(cust),
        make_user(UserRole.agent),
        auto_payload(cust.id, dui_count=1, at_fault_claims_3yr=3),
    )
    assert quote.status == QuoteStatus.rejected
    assert quote.risk_tier == RiskTier.declined
    assert quote.decline_reasons and "DUI" in quote.decline_reasons[0]


async def test_home_and_life_quotes_store_their_own_details() -> None:
    cust = make_customer()
    agent = make_user(UserRole.agent)
    db = MemoryDB(cust)
    home = await quote_service.create_quote(
        db,
        agent,
        QuoteCreate(
            customer_id=cust.id,
            policy_type=PolicyType.home,
            effective_date=TODAY,
            home_rating=home_rating(),
            home_details=home_details(),
        ),
    )
    life = await quote_service.create_quote(
        db,
        agent,
        QuoteCreate(
            customer_id=cust.id,
            policy_type=PolicyType.life,
            effective_date=TODAY,
            life_rating=life_rating(),
            life_details=life_details(),
        ),
    )
    assert home.policy_details and home.policy_details["city"] == "Columbus"
    assert home.rating_inputs and home.rating_inputs["dwelling_coverage"] == "300000"
    assert life.policy_details and life.policy_details["coverage_amount"] == "500000"
    assert life.quoted_premium and life.quoted_premium > 0


def test_create_schema_requires_the_matching_lob_block() -> None:
    with pytest.raises(ValueError, match="home_rating and home_details"):
        QuoteCreate(
            policy_type=PolicyType.home,
            effective_date=TODAY,
            auto_rating=auto_rating(),
            auto_details=auto_details(),
        )


async def test_to_read_round_trips_a_created_quote() -> None:
    cust = make_customer()
    quote = await quote_service.create_quote(
        MemoryDB(cust), make_user(UserRole.agent), auto_payload(cust.id)
    )
    read = quote_service.to_read(quote)
    assert read.id == quote.id and read.status == QuoteStatus.draft
    assert read.rating_factors and read.quoted_premium == quote.quoted_premium


# --------------------------------------------------------------------------- #
# get / access / list                                                          #
# --------------------------------------------------------------------------- #
async def test_get_unknown_quote_is_404() -> None:
    with pytest.raises(NotFoundError) as exc:
        await quote_service.get_quote(MemoryDB(), uuid.uuid4())
    assert exc.value.code == "QUOTE_NOT_FOUND"


@pytest.mark.parametrize("role", [UserRole.agent, UserRole.manager, UserRole.super_admin])
async def test_quote_staff_see_any_quote(role: UserRole) -> None:
    await quote_service.assert_quote_access(MemoryDB(), make_quote(), make_user(role))


async def test_adjuster_has_no_quote_access() -> None:
    with pytest.raises(ForbiddenError):
        await quote_service.assert_quote_access(
            MemoryDB(), make_quote(), make_user(UserRole.adjuster)
        )


async def test_customer_sees_own_quote_only() -> None:
    user = make_user(UserRole.customer)
    cust = make_customer(user)
    db = MemoryDB(cust)
    await quote_service.assert_quote_access(db, make_quote(customer_id=cust.id), user)
    with pytest.raises(ForbiddenError):
        await quote_service.assert_quote_access(db, make_quote(), user)
    with pytest.raises(ForbiddenError):
        await quote_service.assert_quote_access(
            MemoryDB(), make_quote(customer_id=cust.id), user
        )


def _listing_db() -> tuple[MemoryDB, User, Customer, Customer]:
    user = make_user(UserRole.customer)
    mine, other = make_customer(user), make_customer()
    base = datetime(2026, 11, 1, tzinfo=UTC)
    quotes = [
        make_quote(QuoteStatus.draft, customer_id=mine.id, created_at=base),
        make_quote(
            QuoteStatus.approved,
            customer_id=mine.id,
            policy_type=PolicyType.home,
            created_at=base + timedelta(days=1),
        ),
        make_quote(
            QuoteStatus.draft, customer_id=other.id, created_at=base + timedelta(days=2)
        ),
        make_quote(
            QuoteStatus.pending_review,
            customer_id=other.id,
            created_at=base + timedelta(days=3),
        ),
    ]
    return MemoryDB(mine, other, *quotes), user, mine, other


async def test_customer_list_is_scoped_to_their_profile() -> None:
    db, user, mine, _ = _listing_db()
    rows, total = await quote_service.list_quotes(db, user, page=1, per_page=10)
    assert total == 2 and {q.customer_id for q in rows} == {mine.id}
    # newest first
    assert rows[0].created_at > rows[1].created_at


async def test_customer_without_profile_lists_nothing() -> None:
    db, *_ = _listing_db()
    assert await quote_service.list_quotes(
        db, make_user(UserRole.customer), page=1, per_page=10
    ) == ([], 0)


async def test_customer_cannot_widen_list_with_another_customer_id() -> None:
    db, user, mine, other = _listing_db()
    rows, total = await quote_service.list_quotes(
        db, user, page=1, per_page=10, customer_id=other.id
    )
    assert total == 2 and {q.customer_id for q in rows} == {mine.id}


async def test_staff_list_filters_and_pages() -> None:
    db, _, mine, other = _listing_db()
    agent = make_user(UserRole.agent)
    rows, total = await quote_service.list_quotes(db, agent, page=1, per_page=10)
    assert total == 4
    rows, total = await quote_service.list_quotes(
        db, agent, page=1, per_page=10, customer_id=other.id
    )
    assert total == 2 and {q.customer_id for q in rows} == {other.id}
    rows, total = await quote_service.list_quotes(
        db, agent, page=1, per_page=10, status=QuoteStatus.draft
    )
    assert total == 2 and {q.status for q in rows} == {QuoteStatus.draft}
    rows, total = await quote_service.list_quotes(
        db, agent, page=1, per_page=10, policy_type=PolicyType.home
    )
    assert total == 1 and rows[0].customer_id == mine.id
    rows, total = await quote_service.list_quotes(db, agent, page=2, per_page=3)
    assert total == 4 and len(rows) == 1
    assert rows[0].status == QuoteStatus.draft and rows[0].customer_id == mine.id


# --------------------------------------------------------------------------- #
# update_quote                                                                 #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "status",
    [
        QuoteStatus.pending_review,
        QuoteStatus.approved,
        QuoteStatus.rejected,
        QuoteStatus.bound,
    ],
)
async def test_only_drafts_are_editable(status: QuoteStatus) -> None:
    quote = make_quote(status)
    db = MemoryDB(quote)
    with pytest.raises(AppError) as exc:
        await quote_service.update_quote(db, quote.id, QuoteUpdate(notes="x"))
    assert exc.value.code == "QUOTE_NOT_EDITABLE" and exc.value.status_code == 409
    assert quote.notes is None and db.commits == 0


async def test_plain_field_edit_does_not_rerate() -> None:
    quote = make_quote(QuoteStatus.draft)
    quote.rating_factors = [{"marker": True}]
    db = MemoryDB(quote)
    new_eff = TODAY + timedelta(days=30)
    await quote_service.update_quote(
        db, quote.id, QuoteUpdate(notes="call back", effective_date=new_eff)
    )
    assert quote.notes == "call back" and quote.effective_date == new_eff
    assert quote.quoted_premium == Decimal("1200.00")
    assert quote.rating_factors == [{"marker": True}]
    assert db.commits == 1


async def test_new_auto_rating_reprices_the_draft() -> None:
    quote = make_quote(QuoteStatus.draft)
    db = MemoryDB(quote)
    await quote_service.update_quote(db, quote.id, QuoteUpdate(auto_rating=auto_rating()))
    clean = quote.quoted_premium
    assert clean != Decimal("1200.00")
    await quote_service.update_quote(
        db, quote.id, QuoteUpdate(auto_rating=auto_rating(speeding_violations=2))
    )
    assert quote.quoted_premium and clean and quote.quoted_premium > clean
    assert quote.rating_inputs and quote.rating_inputs["speeding_violations"] == 2


async def test_details_only_edit_rerates_from_stored_inputs() -> None:
    quote = make_quote(QuoteStatus.draft)
    quote.rating_inputs = auto_rating(driver_age=22).model_dump(mode="json")
    db = MemoryDB(quote)
    await quote_service.update_quote(
        db, quote.id, QuoteUpdate(auto_details=auto_details(vin="JH4KA8260MC000000"))
    )
    assert quote.policy_details and quote.policy_details["vin"] == "JH4KA8260MC000000"
    assert quote.rating_inputs["driver_age"] == 22
    assert quote.rating_factors  # re-rated


async def test_rerate_into_a_hard_decline_rejects_the_draft() -> None:
    quote = make_quote(QuoteStatus.draft)
    db = MemoryDB(quote)
    await quote_service.update_quote(
        db, quote.id, QuoteUpdate(auto_rating=auto_rating(dui_count=2, at_fault_claims_3yr=3))
    )
    assert quote.status == QuoteStatus.rejected and quote.risk_tier == RiskTier.declined
    assert quote.decline_reasons


async def test_home_draft_rerates_on_home_payload() -> None:
    quote = make_quote(QuoteStatus.draft, policy_type=PolicyType.home)
    quote.rating_inputs = home_rating().model_dump(mode="json")
    db = MemoryDB(quote)
    await quote_service.update_quote(
        db, quote.id, QuoteUpdate(home_details=home_details(city="Dayton"))
    )
    assert quote.policy_details and quote.policy_details["city"] == "Dayton"
    first = quote.quoted_premium
    await quote_service.update_quote(
        db,
        quote.id,
        QuoteUpdate(home_rating=home_rating(dwelling_coverage=Decimal("600000"))),
    )
    assert quote.quoted_premium and first and quote.quoted_premium > first


async def test_life_draft_rerates_on_life_payload() -> None:
    quote = make_quote(QuoteStatus.draft, policy_type=PolicyType.life)
    quote.rating_inputs = life_rating().model_dump(mode="json")
    db = MemoryDB(quote)
    await quote_service.update_quote(
        db,
        quote.id,
        QuoteUpdate(life_details=life_details(coverage_amount=Decimal("250000"))),
    )
    assert quote.policy_details and quote.policy_details["coverage_amount"] == "250000"
    first = quote.quoted_premium
    await quote_service.update_quote(
        db, quote.id, QuoteUpdate(life_rating=life_rating(age=60))
    )
    assert quote.quoted_premium and first and quote.quoted_premium > first


async def test_other_lob_payload_is_ignored() -> None:
    quote = make_quote(QuoteStatus.draft)  # auto
    db = MemoryDB(quote)
    await quote_service.update_quote(db, quote.id, QuoteUpdate(home_rating=home_rating()))
    assert quote.quoted_premium == Decimal("1200.00")
    assert quote.rating_inputs and "dwelling_coverage" not in quote.rating_inputs


# --------------------------------------------------------------------------- #
# submit                                                                       #
# --------------------------------------------------------------------------- #
async def test_submit_moves_draft_to_pending_review() -> None:
    quote = make_quote(QuoteStatus.draft)
    db = MemoryDB(quote)
    await quote_service.submit_quote(db, quote.id)
    assert quote.status == QuoteStatus.pending_review and db.commits == 1


async def test_declined_quote_cannot_be_submitted() -> None:
    quote = make_quote(QuoteStatus.draft)
    quote.decline_reasons = ["flood zone"]
    db = MemoryDB(quote)
    with pytest.raises(AppError) as exc:
        await quote_service.submit_quote(db, quote.id)
    assert exc.value.code == "QUOTE_DECLINED" and exc.value.status_code == 422
    assert quote.status == QuoteStatus.draft


async def test_declined_tier_alone_blocks_submission() -> None:
    quote = make_quote(QuoteStatus.draft)
    quote.risk_tier = RiskTier.declined
    with pytest.raises(AppError) as exc:
        await quote_service.submit_quote(MemoryDB(quote), quote.id)
    assert exc.value.code == "QUOTE_DECLINED"


@pytest.mark.parametrize(
    "status", [QuoteStatus.pending_review, QuoteStatus.approved, QuoteStatus.bound]
)
async def test_submit_from_non_draft_is_an_invalid_transition(status: QuoteStatus) -> None:
    quote = make_quote(status)
    with pytest.raises(AppError) as exc:
        await quote_service.submit_quote(MemoryDB(quote), quote.id)
    assert exc.value.code == "INVALID_QUOTE_TRANSITION" and exc.value.status_code == 409
    assert quote.status == status


async def test_expired_draft_cannot_be_submitted(monkeypatch) -> None:
    class LocalDate(date):
        @classmethod
        def today(cls):
            return datetime.now(UTC).date() - timedelta(days=1)

    monkeypatch.setattr(quote_service, "date", LocalDate, raising=False)
    quote = make_quote(QuoteStatus.draft, expiry=TODAY - timedelta(days=1))
    with pytest.raises(AppError) as exc:
        await quote_service.submit_quote(MemoryDB(quote), quote.id)
    assert exc.value.code == "QUOTE_EXPIRED"
    assert quote.status == QuoteStatus.draft


def test_an_approved_quote_may_still_be_marked_expired_after_its_date() -> None:
    quote = make_quote(QuoteStatus.approved, expiry=TODAY - timedelta(days=3))
    quote_service._transition(quote, QuoteStatus.expired)
    assert quote.status == QuoteStatus.expired


def test_terminal_statuses_have_no_transitions() -> None:
    for status in (QuoteStatus.rejected, QuoteStatus.bound, QuoteStatus.expired):
        quote = make_quote(status)
        with pytest.raises(AppError):
            quote_service._transition(quote, QuoteStatus.approved)


# --------------------------------------------------------------------------- #
# approve                                                                      #
# --------------------------------------------------------------------------- #
async def test_agent_approves_a_normal_quote_with_audit_and_notice(notices: Notices) -> None:
    agent = make_user(UserRole.agent)
    quote = make_quote()
    db = MemoryDB(quote)
    notices.db = db
    await quote_service.approve_quote(db, quote.id, agent)
    assert quote.status == QuoteStatus.approved and quote.underwriter_id == agent.id
    [entry] = db.added_of(AuditLog)
    assert entry.action == "quote.approved" and entry.entity_id == quote.id
    assert entry.actor_id == agent.id and entry.actor_role == UserRole.agent
    assert entry.old_value == {"status": "pending_review"}
    assert entry.new_value == {"status": "approved"}
    [note] = notices.sent
    assert note["customer_id"] == quote.customer_id
    assert note["notification_type"] == NotificationType.quote_ready
    assert note["related_entity_id"] == quote.id and "auto" in note["body"]
    assert notices.queued == [note["id"]]
    assert notices.commits_at_queue == [1]  # emailed only after the commit


async def test_no_email_when_the_customer_has_no_login(notices: Notices) -> None:
    notices.no_user = True
    quote = make_quote()
    await quote_service.approve_quote(MemoryDB(quote), quote.id, make_user(UserRole.agent))
    assert quote.status == QuoteStatus.approved and notices.queued == []


async def test_agent_may_approve_exactly_the_threshold() -> None:
    quote = make_quote(premium=quote_service.LARGE_PREMIUM_THRESHOLD)
    await quote_service.approve_quote(MemoryDB(quote), quote.id, make_user(UserRole.agent))
    assert quote.status == QuoteStatus.approved


async def test_large_premium_needs_a_manager(notices: Notices) -> None:
    quote = make_quote(premium=Decimal("10000.01"))
    db = MemoryDB(quote)
    with pytest.raises(ForbiddenError):
        await quote_service.approve_quote(db, quote.id, make_user(UserRole.agent))
    assert quote.status == QuoteStatus.pending_review and quote.underwriter_id is None
    assert db.added_of(AuditLog) == [] and notices.sent == [] and db.commits == 0


@pytest.mark.parametrize("role", [UserRole.manager, UserRole.super_admin])
async def test_manager_or_admin_approves_large_premium(role: UserRole) -> None:
    quote = make_quote(premium=Decimal("25000"))
    await quote_service.approve_quote(MemoryDB(quote), quote.id, make_user(role))
    assert quote.status == QuoteStatus.approved


@pytest.mark.parametrize(
    "status",
    [QuoteStatus.draft, QuoteStatus.approved, QuoteStatus.rejected, QuoteStatus.bound],
)
async def test_only_pending_quotes_can_be_approved(
    status: QuoteStatus, notices: Notices
) -> None:
    quote = make_quote(status)
    db = MemoryDB(quote)
    with pytest.raises(AppError) as exc:
        await quote_service.approve_quote(db, quote.id, make_user(UserRole.manager))
    assert exc.value.code == "INVALID_QUOTE_TRANSITION"
    assert quote.status == status and notices.sent == []


async def test_expired_pending_quote_cannot_be_approved() -> None:
    quote = make_quote(expiry=TODAY - timedelta(days=1))
    with pytest.raises(AppError) as exc:
        await quote_service.approve_quote(
            MemoryDB(quote), quote.id, make_user(UserRole.manager)
        )
    assert exc.value.code == "QUOTE_EXPIRED"


# --------------------------------------------------------------------------- #
# reject                                                                       #
# --------------------------------------------------------------------------- #
async def test_reject_records_reason_and_underwriter() -> None:
    quote = make_quote()
    quote.notes = "agent note"
    manager = make_user(UserRole.manager)
    db = MemoryDB(quote)
    await quote_service.reject_quote(db, quote.id, manager, "Too many claims")
    assert quote.status == QuoteStatus.rejected and quote.underwriter_id == manager.id
    assert quote.notes == "agent note\n[Rejected] Too many claims"
    assert quote.decline_reasons == ["Too many claims"]
    assert db.commits == 1


async def test_reject_appends_to_existing_decline_reasons() -> None:
    quote = make_quote()
    quote.decline_reasons = ["earlier"]
    await quote_service.reject_quote(
        MemoryDB(quote), quote.id, make_user(UserRole.agent), "second"
    )
    assert quote.decline_reasons == ["earlier", "second"]
    assert quote.notes == "[Rejected] second"


async def test_reject_without_reason_leaves_notes_alone() -> None:
    quote = make_quote()
    await quote_service.reject_quote(
        MemoryDB(quote), quote.id, make_user(UserRole.agent), None
    )
    assert quote.status == QuoteStatus.rejected
    assert quote.notes is None and quote.decline_reasons is None


async def test_draft_cannot_be_rejected_directly() -> None:
    quote = make_quote(QuoteStatus.draft)
    with pytest.raises(AppError) as exc:
        await quote_service.reject_quote(
            MemoryDB(quote), quote.id, make_user(UserRole.agent), "no"
        )
    assert exc.value.code == "INVALID_QUOTE_TRANSITION"


# --------------------------------------------------------------------------- #
# Approval, rejection and audit history                                        #
# --------------------------------------------------------------------------- #
async def test_quote_rejection_is_audited() -> None:
    quote = make_quote()
    db = MemoryDB(quote)
    await quote_service.reject_quote(db, quote.id, make_user(UserRole.manager), "risk")
    assert [a.action for a in db.added_of(AuditLog)] == ["quote.rejected"]


async def test_quote_for_a_since_declined_customer_cannot_be_approved() -> None:
    cust = make_customer(risk_tier=RiskTier.declined)
    quote = make_quote(customer_id=cust.id)
    try:
        await quote_service.approve_quote(
            MemoryDB(cust, quote), quote.id, make_user(UserRole.manager)
        )
    except AppError:
        pass
    assert quote.status != QuoteStatus.approved


@pytest.mark.parametrize("active", [True, False])
async def test_quote_approval_also_notifies_the_quoting_agent(
    notices: Notices, active: bool
) -> None:
    quote = make_quote()
    agent = make_user(UserRole.agent)
    agent.is_active = active
    quote.agent_id = agent.id
    db = MemoryDB(quote, agent)
    await quote_service.approve_quote(db, quote.id, make_user(UserRole.manager))
    from app.models.notification import Notification

    agent_notes = [n for n in db.added_of(Notification) if n.user_id == quote.agent_id]
    assert len(agent_notes) == int(active)
    if active:
        assert notices.queued.count(agent_notes[0].id) == 1


async def test_quote_create_update_and_submit_are_audited() -> None:
    user = make_user(UserRole.customer)
    cust = make_customer(user)
    agent = make_user(UserRole.agent)
    db = MemoryDB(cust)
    quote = await quote_service.create_quote(db, user, auto_payload())
    await quote_service.update_quote(db, quote.id, QuoteUpdate(notes="x"), agent)
    await quote_service.submit_quote(db, quote.id, agent)
    rows = db.added_of(AuditLog)
    assert [a.action for a in rows] == ["quote.created", "quote.updated", "quote.submitted"]
    assert all(a.entity_id == quote.id for a in rows)
    assert rows[0].actor_id == user.id and rows[0].new_value["status"] == "draft"
    assert rows[1].new_value["fields"] == ["notes"]
    assert rows[2].old_value == {"status": "draft"}
    assert rows[2].new_value == {"status": "pending_review"}


async def test_refused_rejection_writes_no_audit_row() -> None:
    quote = make_quote(status=QuoteStatus.bound)
    db = MemoryDB(quote)
    with pytest.raises(AppError):
        await quote_service.reject_quote(db, quote.id, make_user(UserRole.manager), "risk")
    assert db.added_of(AuditLog) == []


async def test_since_declined_customer_gets_422_and_no_audit_row() -> None:
    cust = make_customer(risk_tier=RiskTier.declined)
    quote = make_quote(customer_id=cust.id)
    db = MemoryDB(cust, quote)
    with pytest.raises(AppError) as exc:
        await quote_service.approve_quote(db, quote.id, make_user(UserRole.manager))
    assert exc.value.code == "CUSTOMER_DECLINED" and exc.value.status_code == 422
    assert quote.status == QuoteStatus.pending_review
    assert db.added_of(AuditLog) == []


async def test_null_draft_date() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        QuoteUpdate(effective_date=None)


@pytest.mark.parametrize("field", ["effective_date", "quoted_premium", "policy_details"])
async def test_incomplete_submission(field: str) -> None:
    quote = make_quote(QuoteStatus.draft)
    setattr(quote, field, None)
    with pytest.raises(AppError) as exc:
        await quote_service.submit_quote(MemoryDB(quote), quote.id)
    assert exc.value.code == "QUOTE_INCOMPLETE"
    assert quote.status == QuoteStatus.draft


async def test_details_change_can_trigger_life_decline() -> None:
    cust = make_customer()
    db = MemoryDB(cust)
    quote = await quote_service.create_quote(
        db,
        make_user(UserRole.agent),
        QuoteCreate(
            customer_id=cust.id,
            policy_type=PolicyType.life,
            effective_date=TODAY,
            life_rating=life_rating(age=76),
            life_details=life_details(),
        ),
    )
    await quote_service.update_quote(
        db, quote.id, QuoteUpdate(life_details=life_details(coverage_amount="500001"))
    )
    assert quote.status == QuoteStatus.rejected
    assert quote.rating_inputs["coverage_amount"] == "500001"


async def test_conflicting_coverage_rejected() -> None:
    cust = make_customer()
    with pytest.raises(AppError, match="coverage_amount"):
        await quote_service.create_quote(
            MemoryDB(cust),
            make_user(UserRole.agent),
            QuoteCreate(
                customer_id=cust.id,
                policy_type=PolicyType.life,
                effective_date=TODAY,
                life_rating=life_rating(age=76),
                life_details=life_details(coverage_amount="500001"),
            ),
        )


async def test_rating_edit_updates_bind_details() -> None:
    quote = make_quote(QuoteStatus.draft)
    await quote_service.update_quote(
        MemoryDB(quote), quote.id, QuoteUpdate(auto_rating=auto_rating(annual_mileage=0))
    )
    assert quote.policy_details["annual_mileage"] == 0


async def test_decline_audit_status() -> None:
    cust = make_customer()
    db = MemoryDB(cust)
    await quote_service.create_quote(
        db,
        make_user(UserRole.agent),
        auto_payload(cust.id, dui_count=1, at_fault_claims_3yr=3),
    )
    assert db.added_of(AuditLog)[0].new_value["status"] == "rejected"


def test_half_cent_life_rate() -> None:
    from app.services.rating import rate_life

    # 101.08 * 1.10 * 1.25 = 138.985
    assert rate_life(life_rating(coverage_amount="101080")).annual_premium == Decimal("138.99")


@pytest.mark.parametrize("factory", [auto_details, auto_rating])
def test_no_fractional_cent_deductible(factory) -> None:
    with pytest.raises(ValueError):
        factory(collision_deductible="999.999")
    assert factory(collision_deductible="0.000").collision_deductible == 0


async def test_details_can_correct_legacy_fractional_cent_deductible() -> None:
    quote = make_quote(QuoteStatus.draft)
    quote.rating_inputs["collision_deductible"] = "999.999"
    db = MemoryDB(quote)
    with pytest.raises(AppError) as exc:
        await quote_service.update_quote(
            db, quote.id, QuoteUpdate(auto_details=auto_details())
        )
    assert exc.value.status_code == 422
    await quote_service.update_quote(
        db, quote.id, QuoteUpdate(auto_details=auto_details(collision_deductible="1000"))
    )
    assert quote.rating_inputs["collision_deductible"] == "1000"
    assert quote.policy_details["collision_deductible"] == "1000"


async def test_home_rider_edit_clears_decline_condition() -> None:
    quote = make_quote(QuoteStatus.draft, policy_type=PolicyType.home)
    quote.rating_inputs = home_rating(in_flood_zone=True).model_dump(mode="json")
    await quote_service.update_quote(
        MemoryDB(quote), quote.id, QuoteUpdate(home_details=home_details(flood_coverage=True))
    )
    assert quote.rating_inputs["has_flood_rider"] is True
    assert quote.status == QuoteStatus.draft
