"""Async ``score_claim_fraud`` worker (specs §6.5, §9) and the contact-change signal.

No database: a fake session answers ``scalar``/``scalars`` calls from a queue in
the order ``rescore_claim_fraud`` makes them (claim, policy, customer, prior
claim count, contact-change audit rows, existing signals note).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from app.models.audit import AuditLog
from app.models.claim import Claim, ClaimNote
from app.models.customer import Customer
from app.models.enums import ClaimNoteType, ClaimStatus, ClaimType
from app.models.policy import Policy
from app.services.claim_service import (
    FRAUD_NOTE_PREFIX,
    contact_change_in_audit,
    rescore_claim_fraud,
    score_claim_fraud,
)
from app.workers import tasks


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    async def partitions(self, size):
        for i in range(0, len(self._rows), size):
            yield self._rows[i:i + size]

    async def close(self):
        pass


class QueueSession:
    def __init__(self, *answers: object, audit_rows: list | None = None) -> None:
        self.answers = list(answers)
        self.audit_rows = audit_rows or []
        self.added: list[object] = []
        self.commits = 0

    async def scalar(self, _statement):
        return self.answers.pop(0) if self.answers else None

    async def stream_scalars(self, _statement):
        return _Rows(self.audit_rows)

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    def of(self, kind: type) -> list:
        return [row for row in self.added if isinstance(row, kind)]


def _audit(action: str, *, old=None, new=None) -> AuditLog:
    return AuditLog(
        action=action,
        entity_type="customer" if action.startswith("customer") else "user",
        entity_id=uuid.uuid4(),
        old_value=old,
        new_value=new,
    )


def _fixture(**claim_overrides):
    customer = Customer(id=uuid.uuid4(), user_id=uuid.uuid4())
    policy = Policy(id=uuid.uuid4(), effective_date=date(2025, 1, 1))
    fields: dict = {
        "id": uuid.uuid4(),
        "claim_number": "CLM-2026-000042",
        "policy_id": policy.id,
        "customer_id": customer.id,
        "claim_type": ClaimType.auto_collision,
        "incident_date": date(2026, 11, 20),
        "reported_date": date(2026, 11, 21),
        "description": "Rear-ended at a light",
        "estimated_damage": Decimal("3000"),
        "status": ClaimStatus.submitted,
        "fraud_flag": False,
        "fraud_score": Decimal("0.000"),
        "created_at": datetime(2026, 11, 21, 15, 0, tzinfo=UTC),
    }
    fields.update(claim_overrides)
    return Claim(**fields), policy, customer


# --------------------------------------------------------------------------- #
# Signal detection                                                            #
# --------------------------------------------------------------------------- #
def test_contact_change_detects_phone_and_address_fields() -> None:
    assert contact_change_in_audit(
        [_audit("customer.updated", new={"fields": ["phone"]})]
    )
    assert contact_change_in_audit(
        [_audit("customer.updated", new={"fields": ["city", "zip"]})]
    )


def test_contact_change_ignores_other_profile_fields() -> None:
    assert not contact_change_in_audit(
        [_audit("customer.updated", new={"fields": ["dl_expiry", "dl_number"]})]
    )
    assert not contact_change_in_audit([])


def test_contact_change_from_verified_new_phone_only() -> None:
    changed = _audit(
        "user.phone_verified",
        old={"phone": "***-***-1111"},
        new={"phone": "***-***-2222"},
    )
    same = _audit(
        "user.phone_verified",
        old={"phone": "***-***-1111"},
        new={"phone": "***-***-1111"},
    )
    first = _audit("user.phone_verified", old=None, new={"phone": "***-***-1111"})
    assert contact_change_in_audit([changed])
    assert not contact_change_in_audit([same, first])


def test_contact_change_signal_adds_weight() -> None:
    base = {
        "policy_effective": date(2025, 1, 1),
        "incident_date": date(2026, 6, 1),
        "reported_date": date(2026, 6, 2),
        "estimated_damage": Decimal("2000"),
        "prior_claims_12mo": 0,
    }
    score, flagged, signals = score_claim_fraud(**base, contact_changed_recently=True)
    assert score == Decimal("0.150")
    assert flagged is False
    assert signals and "phone or address" in signals[0]
    # Default keeps the provisional (synchronous) score unchanged.
    assert score_claim_fraud(**base)[0] == Decimal("0.000")


def test_contact_change_can_tip_claim_over_threshold() -> None:
    kwargs = {
        "policy_effective": date(2026, 7, 1),
        "incident_date": date(2026, 7, 2),
        "reported_date": date(2026, 7, 25),
        "estimated_damage": Decimal("2000"),
        "prior_claims_12mo": 3,
    }
    # 0.25 inception + 0.25 frequency + 0.20 late report = 0.70 → flagged.
    assert score_claim_fraud(**kwargs)[1] is True
    kwargs["prior_claims_12mo"] = 0
    assert score_claim_fraud(**kwargs)[1] is False
    assert score_claim_fraud(**kwargs, contact_changed_recently=True)[0] == Decimal("0.600")


# --------------------------------------------------------------------------- #
# rescore_claim_fraud                                                         #
# --------------------------------------------------------------------------- #
async def test_rescore_adds_contact_signal_note_and_audit() -> None:
    claim, policy, customer = _fixture()
    db = QueueSession(
        claim,
        policy,
        customer,
        0,
        None,  # no existing signals note
        audit_rows=[_audit("customer.updated", new={"fields": ["address_line1"]})],
    )

    result = await rescore_claim_fraud(db, claim.id)

    assert result is not None and result.changed
    assert claim.fraud_score == Decimal("0.150")
    assert claim.fraud_flag is False
    (note,) = db.of(ClaimNote)
    assert note.body.startswith(FRAUD_NOTE_PREFIX)
    assert note.note_type == ClaimNoteType.system
    assert note.is_visible_to_customer is False
    [created, entry] = db.of(AuditLog)
    assert created.entity_type == "claim_note" and created.entity_id == note.id
    assert created.actor_id is None and created.actor_role is None
    assert note.body not in str(created.new_value)
    assert entry.action == "claim.fraud_rescored"
    assert entry.old_value == {"fraud_score": "0.000", "fraud_flag": False}
    assert entry.new_value == {"fraud_score": "0.150", "fraud_flag": False}
    assert db.commits == 1


async def test_unchanged_high_damage_signal_is_not_rewritten():
    claim, policy, customer = _fixture(
        estimated_damage=Decimal("50000"), fraud_score=Decimal("0.2")
    )
    note = ClaimNote(id=uuid.uuid4(), claim_id=claim.id, note_type=ClaimNoteType.system,
                     body=FRAUD_NOTE_PREFIX + "High estimated damage (\u2265 $50,000)")
    db = QueueSession(claim, policy, customer, 0, note)
    await rescore_claim_fraud(db, claim.id)
    assert db.added == []


async def test_rescore_is_idempotent() -> None:
    claim, policy, customer = _fixture(fraud_score=Decimal("0.150"))
    rows = [_audit("customer.updated", new={"fields": ["phone"]})]
    signals = score_claim_fraud(
        policy_effective=policy.effective_date,
        incident_date=claim.incident_date,
        reported_date=claim.reported_date,
        estimated_damage=claim.estimated_damage,
        prior_claims_12mo=0,
        contact_changed_recently=True,
    )[2]
    note = ClaimNote(
        claim_id=claim.id,
        note_type=ClaimNoteType.system,
        body=FRAUD_NOTE_PREFIX + "; ".join(signals),
    )
    db = QueueSession(claim, policy, customer, 0, note, audit_rows=rows)

    result = await rescore_claim_fraud(db, claim.id)

    assert result is not None and not result.changed
    assert db.added == []  # no duplicate note, no audit row
    assert note.body == FRAUD_NOTE_PREFIX + "; ".join(signals)


async def test_rescore_updates_existing_sync_note() -> None:
    # Sync scoring wrote a note for the late report; the worker adds the
    # contact change and rewrites that note instead of adding a second one.
    claim, policy, customer = _fixture(
        incident_date=date(2026, 11, 1), fraud_score=Decimal("0.200")
    )
    note = ClaimNote(
        id=uuid.uuid4(),
        claim_id=claim.id,
        note_type=ClaimNoteType.system,
        body=FRAUD_NOTE_PREFIX + "Incident reported more than 14 days after occurrence",
    )
    db = QueueSession(
        claim,
        policy,
        customer,
        0,
        note,
        audit_rows=[_audit("customer.updated", new={"fields": ["phone"]})],
    )

    result = await rescore_claim_fraud(db, claim.id)

    assert result is not None and result.score == Decimal("0.350")
    assert db.of(ClaimNote) == []
    [updated] = [a for a in db.of(AuditLog) if a.entity_type == "claim_note"]
    assert updated.entity_id == note.id
    assert "body" in updated.new_value["fields"]
    assert updated.old_value["signal_count"] == 1 and updated.new_value["signal_count"] == 2
    assert "14 days" not in str((updated.old_value, updated.new_value))
    assert "14 days" in note.body and "phone or address" in note.body


@pytest.mark.parametrize(
    "status",
    [
        ClaimStatus.approved,
        ClaimStatus.rejected,
        ClaimStatus.disputed,
        ClaimStatus.paid,
        ClaimStatus.closed,
    ],
)
async def test_rescore_skips_decided_claims(status: ClaimStatus) -> None:
    """An adjuster's decision was made on the current score; leave it alone."""
    claim, policy, customer = _fixture(
        status=status,
        fraud_score=Decimal("0.100"),
        fraud_flag=False,
        # Would score 0.65 (new policy + late report + high damage) if re-run.
        incident_date=date(2025, 1, 2),
        estimated_damage=Decimal("90000"),
    )
    db = QueueSession(claim, policy, customer, 0, None)

    result = await rescore_claim_fraud(db, claim.id)

    assert result is not None and result.skipped and not result.changed
    assert claim.fraud_score == Decimal("0.100")
    assert claim.fraud_flag is False
    assert db.added == []
    assert len(db.answers) == 4  # never looked past the claim


@pytest.mark.parametrize(
    "status",
    [ClaimStatus.submitted, ClaimStatus.assigned, ClaimStatus.investigating],
)
async def test_rescore_still_runs_for_undecided_claims(status: ClaimStatus) -> None:
    claim, policy, customer = _fixture(status=status, fraud_score=Decimal("0.000"))
    db = QueueSession(claim, policy, customer, 3, None)

    result = await rescore_claim_fraud(db, claim.id)

    assert result is not None and not result.skipped
    assert claim.fraud_score == Decimal("0.250")


def test_score_claim_fraud_task_reports_skip(monkeypatch) -> None:
    from app.services.claim_service import FraudRescore

    skipped = FraudRescore(
        claim_number="CLM-1",
        score=Decimal("0.1"),
        flagged=False,
        signals=[],
        changed=False,
        skipped=True,
    )
    monkeypatch.setattr(tasks, "_run", lambda factory: skipped)

    assert tasks.score_claim_fraud.run("abc") == {
        "claim_id": "abc",
        "skipped": True,
        "changed": False,
    }


async def test_rescore_missing_claim_is_noop() -> None:
    db = QueueSession(None)
    assert await rescore_claim_fraud(db, uuid.uuid4()) is None
    assert db.commits == 0


# --------------------------------------------------------------------------- #
# Enqueue                                                                     #
# --------------------------------------------------------------------------- #
def test_enqueue_without_inline_fallback_never_runs_inline() -> None:
    task = MagicMock()
    task.apply_async.side_effect = ConnectionError("redis down")

    queued = tasks.enqueue(
        task, "abc", description="fraud scoring", inline_fallback=False
    )

    assert queued is False
    task.apply.assert_not_called()


def test_enqueue_queues_task() -> None:
    task = MagicMock()
    assert tasks.enqueue(task, "abc", description="fraud scoring") is True
    task.apply_async.assert_called_once()
    assert task.apply_async.call_args.kwargs["args"] == ("abc",)


def test_score_claim_fraud_task_registered() -> None:
    assert tasks.score_claim_fraud.name == "app.workers.tasks.score_claim_fraud"


async def test_submit_endpoint_enqueues_scoring_after_commit(monkeypatch) -> None:
    from app.api.v1.endpoints import claims as claims_endpoint
    from app.services import claim_service

    order: list[str] = []
    claim, _policy, _customer = _fixture()

    async def _submit(db, actor, payload, *, created_id=None):
        assert created_id is None
        order.append("submitted")  # submit_claim commits before returning
        return claim

    async def _notes(db, c, actor):
        return []

    def _enqueue(task, *args, **kwargs):
        order.append("enqueued")
        assert task is tasks.score_claim_fraud
        assert args == (str(claim.id),)
        assert kwargs.get("inline_fallback", True) is True
        return True

    monkeypatch.setattr(claim_service, "submit_claim", _submit)
    monkeypatch.setattr(claim_service, "list_notes", _notes)
    monkeypatch.setattr(claims_endpoint.claim_service, "to_read", lambda c, viewer, n=None: c)
    monkeypatch.setattr(tasks, "enqueue", _enqueue)

    await claims_endpoint.submit_claim(payload=None, current_user=None, db=None)

    assert order == ["submitted", "enqueued"]


async def test_rescore_runs_inline_once_when_publish_fails(monkeypatch) -> None:
    calls: list[str] = []

    async def _body(claim_id: str) -> None:
        calls.append(claim_id)

    def _publish_fails(*args, **kwargs) -> None:
        raise ConnectionError("redis down")

    monkeypatch.setattr(tasks.score_claim_fraud, "apply_async", _publish_fails)
    monkeypatch.setitem(tasks.INLINE_BODIES, tasks.score_claim_fraud.name, _body)

    assert tasks.enqueue(tasks.score_claim_fraud, "abc", description="fraud scoring") is None
    assert calls == []  # not awaited by the caller
    await tasks.drain_inline_tasks()

    assert calls == ["abc"]


async def test_rescore_publish_success_runs_no_inline(monkeypatch) -> None:
    calls: list[str] = []
    published: list[tuple] = []

    async def _body(claim_id: str) -> None:
        calls.append(claim_id)

    monkeypatch.setattr(
        tasks.score_claim_fraud, "apply_async", lambda *a, **k: published.append(k["args"])
    )
    monkeypatch.setitem(tasks.INLINE_BODIES, tasks.score_claim_fraud.name, _body)

    tasks.enqueue(tasks.score_claim_fraud, "abc", description="fraud scoring")
    await tasks.drain_inline_tasks()

    assert published == [("abc",)]
    assert calls == []


async def test_rescore_inline_body_uses_own_session(monkeypatch) -> None:
    from app.services import claim_service

    seen: dict[str, object] = {}

    async def _with_session(work, *args):
        seen["work"] = work
        seen["args"] = args
        return None

    monkeypatch.setattr(tasks, "_with_session", _with_session)
    claim_id = uuid.uuid4()

    assert await tasks.INLINE_BODIES[tasks.score_claim_fraud.name](str(claim_id)) is None
    assert seen == {"work": claim_service.rescore_claim_fraud, "args": (claim_id,)}
