"""Celery task bodies in ``app.workers.tasks``.

Each task is called through ``.run`` (the plain function Celery wraps), with
the session factory and engine replaced by fakes and the service it delegates
to stubbed, so these tests pin the glue: argument parsing, the session handed
to the service, the summary returned to the result backend, and engine
disposal after each task's private event loop.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.claim import Claim
from app.models.document import Document
from app.models.enums import PaymentStatus
from app.models.policy import Policy
from app.services import (
    claim_service,
    notification_service,
    payment_service,
    pdf_service,
    scheduler_service,
)
from app.services.claim_service import FraudRescore
from app.services.payment_service import SettlementResult
from app.services.scheduler_service import CleanupResult, OverdueSweepResult
from app.workers import tasks


class FakeEngine:
    def __init__(self) -> None:
        self.disposed = 0

    async def dispose(self) -> None:
        self.disposed += 1


class FakeSession:
    """``AsyncSessionLocal()`` stand-in; ``scalar`` answers with a fixed row."""

    opened: list[FakeSession] = []

    def __init__(self, row: Any = None) -> None:
        self.row = row
        self.statements: list[Any] = []

    async def __aenter__(self) -> FakeSession:
        FakeSession.opened.append(self)
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def scalar(self, statement: Any) -> Any:
        self.statements.append(statement)
        if statement.column_descriptions[0]["entity"] is Document:
            return None
        return self.row


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """No DB, no engine: a fake session factory and an engine that counts disposals."""
    state: dict[str, Any] = {"engine": FakeEngine(), "row": None}
    FakeSession.opened = []
    monkeypatch.setattr(tasks, "engine", state["engine"])
    monkeypatch.setattr(tasks, "AsyncSessionLocal", lambda: FakeSession(state["row"]))
    return state


# --------------------------------------------------------------------------- #
# Beat sweeps                                                                  #
# --------------------------------------------------------------------------- #
def test_check_overdue_premiums_task_summarises_the_sweep(worker, monkeypatch, caplog) -> None:
    seen: list[Any] = []

    async def _sweep(db):
        seen.append(db)
        return OverdueSweepResult(
            marked_overdue=3, notifications=2, lapsed_policies=1, failed=4
        )

    monkeypatch.setattr(scheduler_service, "check_overdue_premiums", _sweep)

    with caplog.at_level(logging.INFO, logger=tasks.logger.name):
        result = tasks.check_overdue_premiums.run()

    assert result == {
        "marked_overdue": 3,
        "notifications": 2,
        "lapsed_policies": 1,
        "failed": 4,
    }
    assert seen == FakeSession.opened  # the service got the task's own session
    assert worker["engine"].disposed == 1
    assert "Overdue sweep: marked=3 notifications=2 lapsed=1 failed=4" in caplog.text


def test_cleanup_storage_task_summarises_the_sweep(worker, monkeypatch, caplog) -> None:
    async def _cleanup(db):
        return CleanupResult(temp_deleted=4, orphan_deleted=5)

    purge = AsyncMock()
    monkeypatch.setattr(scheduler_service, "cleanup_idempotency_keys", purge)
    monkeypatch.setattr(scheduler_service, "cleanup_storage", _cleanup)

    with caplog.at_level(logging.INFO, logger=tasks.logger.name):
        result = tasks.cleanup_storage.run()

    purge.assert_awaited_once_with(FakeSession.opened[0])
    assert result == {"temp_deleted": 4, "orphan_deleted": 5}
    assert worker["engine"].disposed == 1
    assert "Storage cleanup: temp=4 orphans=5" in caplog.text


def test_engine_is_disposed_even_when_the_task_body_fails(worker, monkeypatch) -> None:
    async def _boom(db):
        raise RuntimeError("db down")

    monkeypatch.setattr(scheduler_service, "cleanup_idempotency_keys", _boom)

    with pytest.raises(RuntimeError, match="db down"):
        tasks.cleanup_storage.run()
    assert worker["engine"].disposed == 1


# --------------------------------------------------------------------------- #
# Email                                                                        #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("delivered", "expected"), [(True, True), (False, False), (None, False)]
)
def test_send_notification_email_task_parses_the_id(
    worker, monkeypatch, delivered, expected
) -> None:
    calls: list[uuid.UUID] = []

    async def _deliver(db, notification_id):
        calls.append(notification_id)
        return delivered

    monkeypatch.setattr(tasks.settings, "EMAIL_NOTIFICATIONS_ENABLED", True)
    monkeypatch.setattr(notification_service, "deliver_email", _deliver)
    notification_id = uuid.uuid4()

    if delivered:
        assert tasks.send_notification_email.run(str(notification_id)) is expected
    else:
        with pytest.raises(RuntimeError, match="delivery failed"):
            tasks.send_notification_email.run(str(notification_id))
    assert calls == [notification_id]
    assert worker["engine"].disposed == 1


# --------------------------------------------------------------------------- #
# PDF generation                                                               #
# --------------------------------------------------------------------------- #
def _capture_generation(
    monkeypatch: pytest.MonkeyPatch, name: str, *, fail: bool = False
) -> list[tuple[tuple, dict]]:
    calls: list[tuple[tuple, dict]] = []

    async def _generate(*args, **kwargs):
        calls.append((args, kwargs))
        if fail:
            raise ConnectionError("minio down")
        return Document(id=uuid.UUID(int=7))

    monkeypatch.setattr(pdf_service, name, _generate)
    return calls


def test_declaration_task_files_the_document(worker, monkeypatch) -> None:
    policy = Policy(id=uuid.uuid4(), policy_number="AUTO-2026-000123")
    worker["row"] = policy
    calls = _capture_generation(monkeypatch, "generate_policy_declaration")
    actor = uuid.uuid4()

    document_id = tasks.generate_policy_declaration.run(str(policy.id), str(actor))

    assert document_id == str(uuid.UUID(int=7))
    [(args, _)] = calls
    assert args[1] is policy and args[2] == actor
    assert worker["engine"].disposed == 1


def test_replayed_bind_keeps_existing_declaration(worker, monkeypatch):
    policy = Policy(id=uuid.uuid4(), policy_number="AUTO-2026-000123")
    existing_id = uuid.uuid4()
    session = FakeSession(policy)
    session.scalar = AsyncMock(side_effect=[policy, existing_id])
    monkeypatch.setattr(tasks, "AsyncSessionLocal", lambda: session)
    calls = _capture_generation(monkeypatch, "generate_policy_declaration")
    assert tasks.generate_policy_declaration.run(str(policy.id)) == str(existing_id)
    assert calls == []


def test_declaration_task_without_actor_passes_none(worker, monkeypatch) -> None:
    worker["row"] = Policy(id=uuid.uuid4(), policy_number="AUTO-2026-000123")
    calls = _capture_generation(monkeypatch, "generate_policy_declaration")

    tasks.generate_policy_declaration.run(str(worker["row"].id))

    assert calls[0][0][2] is None


def test_declaration_task_for_a_missing_policy_does_nothing(
    worker, monkeypatch, caplog
) -> None:
    calls = _capture_generation(monkeypatch, "generate_policy_declaration")
    policy_id = str(uuid.uuid4())

    with caplog.at_level(logging.WARNING, logger=tasks.logger.name):
        assert tasks.generate_policy_declaration.run(policy_id) is None

    assert calls == []
    assert f"Declaration task: policy {policy_id} not found" in caplog.text


def test_declaration_task_reports_a_generation_failure(worker, monkeypatch) -> None:
    worker["row"] = Policy(id=uuid.uuid4(), policy_number="AUTO-2026-000123")
    _capture_generation(monkeypatch, "generate_policy_declaration", fail=True)

    with pytest.raises(ConnectionError, match="minio down"):
        tasks.generate_policy_declaration.run(str(worker["row"].id))

    assert worker["engine"].disposed == 1


@pytest.mark.parametrize("event_id", [None, uuid.uuid4()])
def test_decision_letter_task_files_the_document(worker, monkeypatch, event_id) -> None:
    claim = Claim(id=uuid.uuid4(), claim_number="CLM-2026-004521")
    worker["row"] = claim
    calls = _capture_generation(monkeypatch, "generate_claim_decision_letter")
    actor = uuid.uuid4()

    document_id = tasks.generate_claim_decision_letter.run(
        str(claim.id), "rejected", str(actor), *([str(event_id)] if event_id else [])
    )

    assert document_id == str(uuid.UUID(int=7))
    [(args, kwargs)] = calls
    assert args[1] is claim
    assert kwargs == {"decision": "rejected", "actor_id": actor, "event_id": event_id}


def test_decision_letter_task_without_actor_passes_none(worker, monkeypatch) -> None:
    worker["row"] = Claim(id=uuid.uuid4(), claim_number="CLM-2026-004521")
    calls = _capture_generation(monkeypatch, "generate_claim_decision_letter")

    tasks.generate_claim_decision_letter.run(str(worker["row"].id), "approved")

    assert calls[0][1]["actor_id"] is None


def test_decision_letter_task_for_a_missing_claim_does_nothing(
    worker, monkeypatch, caplog
) -> None:
    calls = _capture_generation(monkeypatch, "generate_claim_decision_letter")
    claim_id = str(uuid.uuid4())

    with caplog.at_level(logging.WARNING, logger=tasks.logger.name):
        assert tasks.generate_claim_decision_letter.run(claim_id, "approved") is None

    assert calls == []
    assert f"Decision letter task: claim {claim_id} not found" in caplog.text


def test_decision_letter_task_reports_a_generation_failure(
    worker, monkeypatch
) -> None:
    worker["row"] = Claim(id=uuid.uuid4(), claim_number="CLM-2026-004521")
    _capture_generation(monkeypatch, "generate_claim_decision_letter", fail=True)

    with pytest.raises(ConnectionError, match="minio down"):
        tasks.generate_claim_decision_letter.run(str(worker["row"].id), "approved")

    assert worker["engine"].disposed == 1


# --------------------------------------------------------------------------- #
# Payment settlement                                                           #
# --------------------------------------------------------------------------- #
def test_process_payment_queues_the_notification_email(worker, monkeypatch) -> None:
    payment_id = uuid.uuid4()
    notification_id = uuid.uuid4()
    settled: list[uuid.UUID] = []
    queued: list[uuid.UUID] = []

    async def _settle(db, pid):
        settled.append(pid)
        return SettlementResult(
            payment_id=pid,
            outcome="completed",
            status=PaymentStatus.completed,
            notification_id=notification_id,
        )

    monkeypatch.setattr(payment_service, "settle_payment", _settle)
    monkeypatch.setattr(notification_service, "queue_email", queued.append)

    result = tasks.process_payment.run(str(payment_id))

    assert result == {
        "payment_id": str(payment_id),
        "outcome": "completed",
        "status": "completed",
    }
    assert settled == [payment_id]
    assert queued == [notification_id]
    assert worker["engine"].disposed == 1


def test_process_payment_for_a_missing_payment_has_no_status(worker, monkeypatch) -> None:
    queued: list[uuid.UUID] = []

    async def _settle(db, pid):
        return SettlementResult(payment_id=pid, outcome="not_found", status=None)

    monkeypatch.setattr(payment_service, "settle_payment", _settle)
    monkeypatch.setattr(notification_service, "queue_email", queued.append)

    payment_id = str(uuid.uuid4())
    assert tasks.process_payment.run(payment_id) == {
        "payment_id": payment_id,
        "outcome": "not_found",
        "status": None,
    }
    assert queued == []


# --------------------------------------------------------------------------- #
# Fraud scoring                                                                #
# --------------------------------------------------------------------------- #
def test_score_claim_fraud_task_reports_the_new_score(worker, monkeypatch) -> None:
    claim_id = uuid.uuid4()
    seen: list[uuid.UUID] = []

    async def _rescore(db, cid):
        seen.append(cid)
        return FraudRescore(
            claim_number="CLM-2026-004521",
            score=Decimal("0.725"),
            flagged=True,
            signals=["early_claim", "contact_change"],
            changed=True,
        )

    monkeypatch.setattr(claim_service, "rescore_claim_fraud", _rescore)

    assert tasks.score_claim_fraud.run(str(claim_id)) == {
        "claim_id": str(claim_id),
        "fraud_score": "0.725",
        "fraud_flag": True,
        "signals": ["early_claim", "contact_change"],
        "changed": True,
    }
    assert seen == [claim_id]
    assert worker["engine"].disposed == 1


def test_score_claim_fraud_task_for_a_missing_claim(worker, monkeypatch, caplog) -> None:
    async def _rescore(db, cid):
        return None

    monkeypatch.setattr(claim_service, "rescore_claim_fraud", _rescore)
    claim_id = str(uuid.uuid4())

    with caplog.at_level(logging.WARNING, logger=tasks.logger.name):
        assert tasks.score_claim_fraud.run(claim_id) is None

    assert f"Fraud scoring task: claim {claim_id} not found" in caplog.text


# --------------------------------------------------------------------------- #
# enqueue / background bookkeeping edge paths                                  #
# --------------------------------------------------------------------------- #
def test_sync_enqueue_logs_when_the_inline_fallback_also_fails(caplog) -> None:
    task = MagicMock()
    task.apply_async.side_effect = ConnectionError("redis down")
    task.apply.return_value.failed.return_value = True

    with caplog.at_level(logging.ERROR, logger=tasks.logger.name):
        assert tasks.enqueue(task, "abc", flag=1, description="email") is False

    task.apply.assert_called_once_with(args=("abc",), kwargs={"flag": 1})
    messages = [r.getMessage() for r in caplog.records]
    assert "Could not enqueue email; running inline as a fallback" in messages
    assert "Inline fallback for email also failed" in messages


def test_sync_enqueue_inline_success_is_quiet_but_reports_not_queued(caplog) -> None:
    task = MagicMock()
    task.apply_async.side_effect = ConnectionError("redis down")
    task.apply.return_value.failed.return_value = False

    with caplog.at_level(logging.ERROR, logger=tasks.logger.name):
        assert tasks.enqueue(task, "abc", description="email") is False

    assert "also failed" not in caplog.text


async def test_background_enqueue_without_inline_body_skips_the_fallback(caplog) -> None:
    task = MagicMock()
    task.name = "app.workers.tasks.not_registered"
    task.apply_async.side_effect = ConnectionError("redis down")

    with caplog.at_level(logging.ERROR, logger=tasks.logger.name):
        assert tasks.enqueue(task, "abc", description="mystery") is None
        await tasks.drain_inline_tasks()

    assert "No inline body for mystery; skipping inline fallback" in caplog.text


async def test_background_enqueue_without_inline_fallback_only_logs(caplog) -> None:
    task = MagicMock()
    task.apply_async.side_effect = ConnectionError("redis down")

    with caplog.at_level(logging.ERROR, logger=tasks.logger.name):
        tasks.enqueue(task, "abc", description="best effort", inline_fallback=False)
        await tasks.drain_inline_tasks()

    assert "Could not enqueue best effort; skipping" in caplog.text


async def test_failed_inline_body_is_logged_by_the_done_callback(monkeypatch, caplog) -> None:
    async def _body(notification_id: str) -> bool:
        raise RuntimeError("smtp down too")

    task = MagicMock()
    task.name = tasks.send_notification_email.name
    task.apply_async.side_effect = ConnectionError("redis down")
    monkeypatch.setitem(tasks.INLINE_BODIES, task.name, _body)

    with caplog.at_level(logging.ERROR, logger=tasks.logger.name):
        tasks.enqueue(task, "n1", description="email")
        await tasks.drain_inline_tasks()
        await asyncio.sleep(0)  # let the done callback run

    [record] = [
        r for r in caplog.records if r.getMessage() == "Inline fallback for email also failed"
    ]
    assert record.exc_info is not None and isinstance(record.exc_info[1], RuntimeError)
    assert not tasks._inline_tasks


async def test_cancelled_background_enqueue_is_logged(caplog) -> None:
    gate = asyncio.Event()

    async def _never() -> None:
        await gate.wait()

    bg = asyncio.get_running_loop().create_task(_never())
    tasks._track(bg, "slow email")
    await asyncio.sleep(0)
    bg.cancel()

    with caplog.at_level(logging.WARNING, logger=tasks.logger.name):
        await tasks.drain_inline_tasks()
        await asyncio.sleep(0)  # let the done callback run

    assert "Background enqueue for slow email was cancelled" in caplog.text
    assert bg not in tasks._inline_tasks


async def test_drain_shares_timeout_with_nested_tasks(monkeypatch) -> None:
    loop = asyncio.get_running_loop()
    now = loop.time()
    waits = []
    parent, child = loop.create_future(), loop.create_future()
    tracked = {parent}

    async def finish_task(pending, *, timeout):
        nonlocal now
        waits.append(timeout)
        now += 4
        [task] = pending
        task.set_result(None)
        if task is parent:
            tracked.add(child)
        return {task}, set()

    monkeypatch.setattr(tasks, "_inline_tasks", tracked)
    monkeypatch.setattr(loop, "time", lambda: now)
    monkeypatch.setattr(asyncio, "wait", finish_task)
    await tasks.drain_inline_tasks(timeout=10)
    assert waits == [10, 6]


async def test_drain_gives_up_after_its_timeout(caplog) -> None:
    gate = asyncio.Event()

    async def _stuck() -> None:
        await gate.wait()

    bg = asyncio.get_running_loop().create_task(_stuck())
    tasks._track(bg, "stuck")
    try:
        with caplog.at_level(logging.WARNING, logger=tasks.logger.name):
            await tasks.drain_inline_tasks(timeout=0.01)
        assert "1 inline fallback(s) still running" in caplog.text
        assert not bg.done()
    finally:
        gate.set()
        await tasks.drain_inline_tasks()
        await asyncio.sleep(0)
    assert bg.done() and bg not in tasks._inline_tasks


async def test_drain_ignores_tasks_from_other_loops() -> None:
    class _ForeignTask:
        """A pending fallback that belongs to some other event loop."""

        def get_loop(self) -> object:
            return object()

        def done(self) -> bool:
            return False

    foreign: Any = _ForeignTask()
    tasks._inline_tasks.add(foreign)
    try:
        # Would hang (or raise) if it tried to wait on another loop's task.
        await asyncio.wait_for(tasks.drain_inline_tasks(), timeout=1)
    finally:
        tasks._inline_tasks.discard(foreign)
