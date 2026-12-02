"""Celery task entry points.

Each task opens a fresh async session, runs the matching service function, and
returns a JSON-serializable summary for the result backend / logs.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from app.core.database import AsyncSessionLocal, engine
from app.services import pdf_service, scheduler_service
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


def _run(coro_factory: Callable[[], Awaitable[Any]]) -> Any:
    """Run an async coroutine from a sync Celery worker process.

    Celery workers are synchronous. Each task gets a fresh asyncio loop, so the
    shared async engine must be disposed afterwards — otherwise the next task
    finds connection Futures still attached to the closed loop.
    """

    async def _runner() -> Any:
        try:
            return await coro_factory()
        finally:
            # A task body may itself enqueue work (e.g. the overdue sweep queues
            # emails); if the broker was down that work runs inline on this
            # loop, so let it finish before the loop and its connections go.
            await drain_inline_tasks()
            await engine.dispose()

    return asyncio.run(_runner())


async def _with_session(work: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
    async with AsyncSessionLocal() as db:
        return await work(db, *args, **kwargs)


@celery_app.task(name="app.workers.tasks.check_overdue_premiums")
def check_overdue_premiums() -> dict[str, int]:
    result = _run(lambda: _with_session(scheduler_service.check_overdue_premiums))
    logger.info(
        "Overdue sweep: marked=%s notifications=%s lapsed=%s",
        result.marked_overdue,
        result.notifications,
        result.lapsed_policies,
    )
    return {
        "marked_overdue": result.marked_overdue,
        "notifications": result.notifications,
        "lapsed_policies": result.lapsed_policies,
    }


@celery_app.task(name="app.workers.tasks.cleanup_storage")
def cleanup_storage() -> dict[str, int]:
    result = _run(lambda: _with_session(scheduler_service.cleanup_storage))
    logger.info(
        "Storage cleanup: temp=%s orphans=%s",
        result.temp_deleted,
        result.orphan_deleted,
    )
    return {
        "temp_deleted": result.temp_deleted,
        "orphan_deleted": result.orphan_deleted,
    }


async def _send_notification_email(notification_id: str) -> bool:
    from app.services import notification_service

    return bool(
        await _with_session(notification_service.deliver_email, uuid.UUID(notification_id))
    )


@celery_app.task(name="app.workers.tasks.send_notification_email")
def send_notification_email(notification_id: str) -> bool:
    """Deliver one notification by email and mark ``sent_via_email``."""
    return bool(_run(lambda: _send_notification_email(notification_id)))


async def _generate_policy_declaration(
    policy_id: str, actor_id: str | None = None
) -> str | None:
    from sqlalchemy import select

    from app.models.policy import Policy

    async with AsyncSessionLocal() as db:
        policy = await db.scalar(select(Policy).where(Policy.id == uuid.UUID(policy_id)))
        if policy is None:
            logger.warning("Declaration task: policy %s not found", policy_id)
            return None
        document = await pdf_service.try_generate(
            pdf_service.generate_policy_declaration(
                db,
                policy,
                uuid.UUID(actor_id) if actor_id else None,
            ),
            description=f"declaration for {policy.policy_number}",
        )
        return str(document.id) if document else None


@celery_app.task(name="app.workers.tasks.generate_policy_declaration")
def generate_policy_declaration(policy_id: str, actor_id: str | None = None) -> str | None:
    """Render and file a declaration page after bind."""
    return _run(lambda: _generate_policy_declaration(policy_id, actor_id))


async def _generate_claim_decision_letter(
    claim_id: str, decision: str, actor_id: str | None = None
) -> str | None:
    from sqlalchemy import select

    from app.models.claim import Claim

    async with AsyncSessionLocal() as db:
        claim = await db.scalar(select(Claim).where(Claim.id == uuid.UUID(claim_id)))
        if claim is None:
            logger.warning("Decision letter task: claim %s not found", claim_id)
            return None
        document = await pdf_service.try_generate(
            pdf_service.generate_claim_decision_letter(
                db,
                claim,
                decision=decision,
                actor_id=uuid.UUID(actor_id) if actor_id else None,
            ),
            description=f"{decision} letter for {claim.claim_number}",
        )
        return str(document.id) if document else None


@celery_app.task(name="app.workers.tasks.generate_claim_decision_letter")
def generate_claim_decision_letter(
    claim_id: str, decision: str, actor_id: str | None = None
) -> str | None:
    """Render and file an approval/rejection letter after adjudication."""
    return _run(lambda: _generate_claim_decision_letter(claim_id, decision, actor_id))


@celery_app.task(name="app.workers.tasks.process_payment")
def process_payment(payment_id: str) -> dict[str, str | None]:
    """Simulate ACH/card settlement for one ``pending`` payment (specs §9).

    Safe to retry or run twice: payments that are no longer pending are skipped.
    Not yet enqueued anywhere — payments are still recorded as ``completed``
    at the API — so this is ready for when recording switches to ``pending``.
    """
    from app.services import notification_service, payment_service

    result = _run(
        lambda: _with_session(payment_service.settle_payment, uuid.UUID(payment_id))
    )
    if result.notification_id:
        notification_service.queue_email(result.notification_id)
    logger.info("Payment %s settlement: %s", payment_id, result.outcome)
    return {
        "payment_id": payment_id,
        "outcome": result.outcome,
        "status": result.status.value if result.status else None,
    }


@celery_app.task(name="app.workers.tasks.score_claim_fraud")
def score_claim_fraud(claim_id: str) -> dict[str, Any] | None:
    """Full rule-based fraud scoring after ``claim.submitted`` (specs §6.5, §9).

    Replaces the provisional score computed synchronously at submit. Idempotent:
    safe to retry or run again later.
    """
    from app.services import claim_service

    result = _run(
        lambda: _with_session(claim_service.rescore_claim_fraud, uuid.UUID(claim_id))
    )
    if result is None:
        logger.warning("Fraud scoring task: claim %s not found", claim_id)
        return None
    logger.info(
        "Fraud score for %s: %s (flag=%s, changed=%s)",
        result.claim_number,
        result.score,
        result.flagged,
        result.changed,
    )
    return {
        "claim_id": claim_id,
        "fraud_score": str(result.score),
        "fraud_flag": result.flagged,
        "signals": result.signals,
        "changed": result.changed,
    }


# Publish retry policy for ``enqueue`` only (Celery's default is 3 retries);
# worker/beat publishes keep the default resilience.
ENQUEUE_RETRY_POLICY = {
    "max_retries": 1,
    "interval_start": 0,
    "interval_step": 0.2,
    "interval_max": 0.2,
}

# Async bodies that ``enqueue`` may run directly on a caller's event loop when
# the broker is down. Only tasks enqueued with ``inline_fallback=True`` need one.
INLINE_BODIES: dict[str, Callable[..., Coroutine[Any, Any, Any]]] = {
    send_notification_email.name: _send_notification_email,
    generate_policy_declaration.name: _generate_policy_declaration,
    generate_claim_decision_letter.name: _generate_claim_decision_letter,
}

# Strong references so in-flight fallbacks are not garbage-collected mid-run.
_inline_tasks: set[asyncio.Task[Any]] = set()


def _inline_done(description: str) -> Callable[[asyncio.Task[Any]], None]:
    def _callback(bg: asyncio.Task[Any]) -> None:
        _inline_tasks.discard(bg)
        if bg.cancelled():
            logger.warning("Inline fallback for %s was cancelled", description)
        elif (exc := bg.exception()) is not None:
            logger.error("Inline fallback for %s also failed", description, exc_info=exc)

    return _callback


async def drain_inline_tasks(timeout: float | None = None) -> None:
    """Wait for inline fallbacks started on the current loop to finish."""
    loop = asyncio.get_running_loop()
    while pending := [t for t in _inline_tasks if t.get_loop() is loop and not t.done()]:
        done, _ = await asyncio.wait(pending, timeout=timeout)
        if not done:
            logger.warning("%d inline fallback(s) still running", len(pending))
            return


def enqueue(
    task, *args, description: str, inline_fallback: bool = True, **kwargs
) -> bool:
    """Send a task to the broker; fall back to running it inline if Redis is down.

    PDF generation and similar side effects must not fail the HTTP request when
    the worker stack is unavailable — the portfolio demo should still bind a
    policy on a laptop with only ``backend`` running. With
    ``inline_fallback=False`` a broker failure is only logged (the caller
    already has a usable result). Returns whether the task was queued.

    Inside a running event loop (FastAPI endpoints, or a task body under
    ``_run``) the fallback cannot use ``task.apply()``: the Celery wrapper calls
    ``asyncio.run`` (which raises there) and disposes the shared engine. The
    async body is instead scheduled as a background task on the *same* loop, so
    it uses the shared engine exactly as a request handler does and never
    disposes it. Callers commit before enqueueing, so the body sees the rows.
    """
    try:
        # Fire-and-forget: nothing reads these results, and ignore_result skips
        # the result-backend subscribe that ``delay()`` does first (20 retries
        # 1s apart when Redis is down). One quick publish retry, then fall back.
        task.apply_async(
            args=args,
            kwargs=kwargs,
            ignore_result=True,
            retry_policy=ENQUEUE_RETRY_POLICY,
        )
        return True
    except Exception:
        if not inline_fallback:
            logger.exception("Could not enqueue %s; skipping", description)
            return False
        logger.exception("Could not enqueue %s; running inline as a fallback", description)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is None:
        # Sync caller, no loop: the Celery wrapper's own asyncio.run is safe here.
        result = task.apply(args=args, kwargs=kwargs)
        if result.failed():
            logger.error("Inline fallback for %s also failed", description)
        return False

    body = INLINE_BODIES.get(getattr(task, "name", ""))
    if body is None:
        logger.error("No inline body for %s; skipping inline fallback", description)
        return False
    bg = loop.create_task(body(*args, **kwargs), name=f"inline fallback: {description}")
    _inline_tasks.add(bg)
    bg.add_done_callback(_inline_done(description))
    return False
