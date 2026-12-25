"""Celery task entry points.

Each task opens a fresh async session, runs the matching service function, and
returns a JSON-serializable summary for the result backend / logs.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
import weakref
from collections.abc import Awaitable, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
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
        "Overdue sweep: marked=%s notifications=%s lapsed=%s failed=%s",
        result.marked_overdue,
        result.notifications,
        result.lapsed_policies,
        result.failed,
    )
    return {
        "marked_overdue": result.marked_overdue,
        "notifications": result.notifications,
        "lapsed_policies": result.lapsed_policies,
        "failed": result.failed,
    }


@celery_app.task(name="app.workers.tasks.cleanup_storage")
def cleanup_storage() -> dict[str, int]:
    async def sweep(db: AsyncSession) -> scheduler_service.CleanupResult:
        await scheduler_service.cleanup_idempotency_keys(db)
        return await scheduler_service.cleanup_storage(db)

    result = _run(lambda: _with_session(sweep))
    logger.info(
        "Storage cleanup: temp=%s orphans=%s",
        result.temp_deleted,
        result.orphan_deleted,
    )
    return {
        "temp_deleted": result.temp_deleted,
        "orphan_deleted": result.orphan_deleted,
    }


@celery_app.task(name="app.workers.tasks.sweep_notification_emails")
def sweep_notification_emails() -> int:
    from app.services import notification_service

    return int(_run(lambda: _with_session(notification_service.sweep_emails)))


async def _send_notification_email(notification_id: str) -> bool:
    from app.services import notification_service

    delivered = await _with_session(
        notification_service.deliver_email, uuid.UUID(notification_id)
    )
    if not delivered and settings.EMAIL_NOTIFICATIONS_ENABLED:
        raise RuntimeError("Notification email delivery failed")
    return bool(delivered)


@celery_app.task(name="app.workers.tasks.send_notification_email")
def send_notification_email(notification_id: str) -> bool:
    """Deliver one notification by email and mark ``sent_via_email``."""
    return bool(_run(lambda: _send_notification_email(notification_id)))


async def _generate_policy_declaration(
    policy_id: str, actor_id: str | None = None
) -> str | None:
    from sqlalchemy import select

    from app.models.document import Document
    from app.models.enums import DocumentOwnerType, DocumentType
    from app.models.policy import Policy

    async with AsyncSessionLocal() as db:
        # Serialize duplicate deliveries of the same bind event.
        policy = await db.scalar(
            select(Policy).where(Policy.id == uuid.UUID(policy_id)).with_for_update()
        )
        if policy is None:
            logger.warning("Declaration task: policy %s not found", policy_id)
            return None
        existing = await db.scalar(
            select(Document.id).where(
                Document.owner_type == DocumentOwnerType.policy,
                Document.owner_id == policy.id,
                Document.document_type == DocumentType.policy_pdf,
                Document.file_name == f"declaration-{policy.policy_number}.pdf",
                Document.is_verified.is_(True),
            )
        )
        if existing is not None:
            return str(existing)
        document = await pdf_service.generate_policy_declaration(
            db,
            policy,
            uuid.UUID(actor_id) if actor_id else None,
        )
        return str(document.id) if document else None


@celery_app.task(name="app.workers.tasks.generate_policy_declaration")
def generate_policy_declaration(policy_id: str, actor_id: str | None = None) -> str | None:
    """Render and file a declaration page after bind."""
    return _run(lambda: _generate_policy_declaration(policy_id, actor_id))


async def _generate_claim_decision_letter(
    claim_id: str, decision: str, actor_id: str | None = None, event_id: str | None = None
) -> str | None:
    from sqlalchemy import select

    from app.models.claim import Claim

    async with AsyncSessionLocal() as db:
        claim = await db.scalar(select(Claim).where(Claim.id == uuid.UUID(claim_id)))
        if claim is None:
            logger.warning("Decision letter task: claim %s not found", claim_id)
            return None
        document = await pdf_service.generate_claim_decision_letter(
            db,
            claim,
            decision=decision,
            event_id=uuid.UUID(event_id) if event_id else None,
            actor_id=uuid.UUID(actor_id) if actor_id else None,
        )
        return str(document.id) if document else None


@celery_app.task(name="app.workers.tasks.generate_claim_decision_letter")
def generate_claim_decision_letter(
    claim_id: str, decision: str, actor_id: str | None = None, event_id: str | None = None
) -> str | None:
    """Render and file an approval/rejection letter after adjudication."""
    return _run(
        lambda: _generate_claim_decision_letter(claim_id, decision, actor_id, event_id)
    )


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


def _fraud_summary(claim_id: str, result: Any) -> dict[str, Any] | None:
    if result is None:
        logger.warning("Fraud scoring task: claim %s not found", claim_id)
        return None
    if result.skipped:
        return {"claim_id": claim_id, "skipped": True, "changed": False}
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


async def _score_claim_fraud(claim_id: str) -> dict[str, Any] | None:
    """Inline-fallback body: own session, row lock and commit, like the worker."""
    from app.services import claim_service

    result = await _with_session(claim_service.rescore_claim_fraud, uuid.UUID(claim_id))
    return _fraud_summary(claim_id, result)


@celery_app.task(name="app.workers.tasks.score_claim_fraud")
def score_claim_fraud(claim_id: str) -> dict[str, Any] | None:
    """Full rule-based fraud scoring after ``claim.submitted`` (specs §6.5, §9).

    Replaces the provisional score computed synchronously at submit. Idempotent:
    safe to retry or run again later. Claims an adjuster has already decided are
    left untouched (logged and skipped).
    """
    from app.services import claim_service

    result = _run(
        lambda: _with_session(claim_service.rescore_claim_fraud, uuid.UUID(claim_id))
    )
    return _fraud_summary(claim_id, result)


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
    score_claim_fraud.name: _score_claim_fraud,
}

# Strong references so in-flight background publishes and inline fallbacks are
# not garbage-collected mid-run.
_inline_tasks: set[asyncio.Task[Any]] = set()

# Inline fallback bodies run on the API loop and share the API's DB pool
# (pool 5 + overflow 10). Cap how many run at once per loop so a burst while
# Redis is down queues here instead of starving request handlers of
# connections. Publishing is not limited, only the inline bodies.
INLINE_FALLBACK_LIMIT = 3
_inline_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _inline_semaphore() -> asyncio.Semaphore:
    """Return the inline-fallback semaphore for the running loop."""
    loop = asyncio.get_running_loop()
    sem = _inline_semaphores.get(loop)
    if sem is None:
        sem = _inline_semaphores[loop] = asyncio.Semaphore(INLINE_FALLBACK_LIMIT)
    return sem


def _inline_done(description: str) -> Callable[[asyncio.Task[Any]], None]:
    def _callback(bg: asyncio.Task[Any]) -> None:
        _inline_tasks.discard(bg)
        if bg.cancelled():
            logger.warning("Background enqueue for %s was cancelled", description)
        elif (exc := bg.exception()) is not None:
            logger.error("Inline fallback for %s also failed", description, exc_info=exc)

    return _callback


async def drain_inline_tasks(timeout: float | None = None) -> None:
    """Wait for inline fallbacks started on the current loop to finish."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout if timeout is not None else None
    while pending := [t for t in _inline_tasks if t.get_loop() is loop and not t.done()]:
        remaining = None if deadline is None else max(0.0, deadline - loop.time())
        done, _ = await asyncio.wait(pending, timeout=remaining)
        if not done:
            logger.warning("%d inline fallback(s) still running", len(pending))
            return


# Dedicated threads for broker publishes from async code. Not the loop's default
# executor: that one is shared with asyncpg's DNS lookups, so publishes hung on
# a dead Redis could starve database connects. Created lazily and recreated
# after ``shutdown_publish_executor`` (tests run the app lifespan repeatedly).
PUBLISH_EXECUTOR_WORKERS = 2
PUBLISH_THREAD_PREFIX = "enqueue-publish"
_publish_executor: ThreadPoolExecutor | None = None
_publish_executor_lock = threading.Lock()


def _get_publish_executor() -> ThreadPoolExecutor:
    global _publish_executor
    with _publish_executor_lock:
        if _publish_executor is None:
            _publish_executor = ThreadPoolExecutor(
                max_workers=PUBLISH_EXECUTOR_WORKERS,
                thread_name_prefix=PUBLISH_THREAD_PREFIX,
            )
        return _publish_executor


def shutdown_publish_executor() -> None:
    """Drop queued publishes and don't wait for hung ones (API shutdown)."""
    global _publish_executor
    with _publish_executor_lock:
        executor, _publish_executor = _publish_executor, None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


def _publish(task: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    # Fire-and-forget: nothing reads these results, and ignore_result skips
    # the result-backend subscribe that ``delay()`` does first (20 retries
    # 1s apart when Redis is down). One quick publish retry, then fall back.
    task.apply_async(
        args=args,
        kwargs=kwargs,
        ignore_result=True,
        retry_policy=ENQUEUE_RETRY_POLICY,
    )


def _track(bg: asyncio.Task[Any], description: str) -> None:
    _inline_tasks.add(bg)
    bg.add_done_callback(_inline_done(description))


def enqueue(
    task, *args, description: str, inline_fallback: bool = True, **kwargs
) -> bool | None:
    """Send a task to the broker; fall back to running it inline if Redis is down.

    PDF generation and similar side effects must not fail the HTTP request when
    the worker stack is unavailable — the portfolio demo should still bind a
    policy on a laptop with only ``backend`` running. With
    ``inline_fallback=False`` a broker failure is only logged (the caller
    already has a usable result).

    Without a running event loop (sync callers, Celery task bodies outside
    ``_run``) the publish happens right here and the return value says whether
    the task was queued.

    Inside a running event loop (FastAPI endpoints, or a task body under
    ``_run``) the broker publish is blocking socket I/O that can take seconds
    when Redis is down, so it must not run on the loop. ``enqueue`` instead
    starts a tracked background task on that loop which awaits the publish on a
    small dedicated thread pool and returns ``None`` immediately (outcome not yet known). If
    the publish fails, that background coroutine — which resumes on the
    caller's loop, not in the thread — runs the inline fallback there. The
    fallback cannot use ``task.apply()``: the Celery wrapper calls
    ``asyncio.run`` (which raises in a running loop) and disposes the shared
    engine. The async body is awaited on the *same* loop instead, so it uses the
    shared engine exactly as a request handler does and never disposes it.
    Callers commit before enqueueing, so the body sees the rows.
    ``drain_inline_tasks`` waits for these background tasks too.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is not None:
        bg = loop.create_task(
            _enqueue_in_background(
                task, args, kwargs, description=description, inline_fallback=inline_fallback
            ),
            name=f"enqueue: {description}",
        )
        _track(bg, description)
        return None

    try:
        _publish(task, args, kwargs)
        return True
    except Exception:
        if not inline_fallback:
            logger.exception("Could not enqueue %s; skipping", description)
            return False
        logger.exception("Could not enqueue %s; running inline as a fallback", description)

    # Sync caller, no loop: the Celery wrapper's own asyncio.run is safe here.
    result = task.apply(args=args, kwargs=kwargs)
    if result.failed():
        logger.error("Inline fallback for %s also failed", description)
    return False


async def _enqueue_in_background(
    task: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    description: str,
    inline_fallback: bool,
) -> bool:
    """Publish off-loop; on failure run the inline fallback on *this* loop."""
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(_get_publish_executor(), _publish, task, args, kwargs)
        return True
    except Exception:
        if not inline_fallback:
            logger.exception("Could not enqueue %s; skipping", description)
            return False
        logger.exception("Could not enqueue %s; running inline as a fallback", description)

    # Back on the caller's event loop here (the executor only ran the publish
    # in the thread), so the async body shares the app's engine and loop.
    body = INLINE_BODIES.get(getattr(task, "name", ""))
    if body is None:
        logger.error("No inline body for %s; skipping inline fallback", description)
        return False
    async with _inline_semaphore():
        await body(*args, **kwargs)
    return False
