"""``worker_tasks.enqueue`` inline fallback when the broker is unavailable.

The web app calls ``enqueue`` from async endpoints, i.e. inside a running event
loop, where ``asyncio.run`` is not allowed. The fallback must still deliver the
email / PDF on that loop, and must never dispose the web app's shared engine.
"""

from __future__ import annotations

import asyncio
import uuid
import weakref
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.services import notification_service
from app.workers import tasks
from app.workers.celery_app import celery_app


class _FakeEngine:
    def __init__(self) -> None:
        self.disposed = 0

    async def dispose(self) -> None:
        self.disposed += 1


class _FakeSession:
    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


def _broker_down(*args: Any, **kwargs: Any) -> None:
    raise ConnectionError("redis down")


@pytest.fixture
def broker_down(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Broker publish fails; the email body records calls; no real DB/engine."""
    state: dict[str, Any] = {"delivered": [], "engine": _FakeEngine()}

    async def _deliver(db: object, notification_id: uuid.UUID) -> bool:
        await asyncio.sleep(0)
        state["delivered"].append(notification_id)
        return True

    monkeypatch.setattr(tasks.send_notification_email, "apply_async", _broker_down)
    monkeypatch.setattr(notification_service, "deliver_email", _deliver)
    monkeypatch.setattr(tasks, "AsyncSessionLocal", _FakeSession)
    monkeypatch.setattr(tasks, "engine", state["engine"])
    return state


async def _settle(state: dict[str, Any], expected: int) -> None:
    for _ in range(100):
        if len(state["delivered"]) >= expected:
            return
        await asyncio.sleep(0.01)


async def test_fallback_runs_inside_running_event_loop(broker_down: dict[str, Any]) -> None:
    notification_id = uuid.uuid4()

    queued = tasks.enqueue(
        tasks.send_notification_email,
        str(notification_id),
        description="email",
    )
    await _settle(broker_down, 1)

    assert queued is None  # outcome is decided off-loop, after we return
    assert broker_down["delivered"] == [notification_id]


async def test_fallback_in_web_loop_never_disposes_shared_engine(
    broker_down: dict[str, Any],
) -> None:
    tasks.enqueue(tasks.send_notification_email, str(uuid.uuid4()), description="email")
    await _settle(broker_down, 1)

    assert broker_down["delivered"]
    assert broker_down["engine"].disposed == 0


def test_fallback_without_running_loop_runs_synchronously(
    broker_down: dict[str, Any],
) -> None:
    notification_id = uuid.uuid4()

    queued = tasks.enqueue(
        tasks.send_notification_email, str(notification_id), description="email"
    )

    assert queued is False
    assert broker_down["delivered"] == [notification_id]
    # A sync caller gets its own short-lived loop, so disposing is correct there.
    assert broker_down["engine"].disposed == 1


def test_worker_run_waits_for_inline_fallbacks_before_disposing(
    broker_down: dict[str, Any],
) -> None:
    """A task body (e.g. the overdue sweep) that queues email inside ``_run``."""
    notification_id = uuid.uuid4()
    order: list[str] = []

    class _OrderedEngine(_FakeEngine):
        async def dispose(self) -> None:
            order.append(f"dispose after {len(broker_down['delivered'])} emails")

    tasks.engine = _OrderedEngine()  # monkeypatch fixture restores it

    async def _sweep() -> None:
        notification_service.queue_email(notification_id)

    tasks._run(_sweep)

    assert broker_down["delivered"] == [notification_id]
    assert order == ["dispose after 1 emails"]


async def test_drain_inline_tasks_awaits_pending_fallbacks(
    broker_down: dict[str, Any],
) -> None:
    tasks.enqueue(tasks.send_notification_email, str(uuid.uuid4()), description="email")

    await tasks.drain_inline_tasks()

    assert len(broker_down["delivered"]) == 1


def test_pdf_tasks_have_inline_bodies() -> None:
    for task in (
        tasks.send_notification_email,
        tasks.generate_policy_declaration,
        tasks.generate_claim_decision_letter,
    ):
        assert task.name in tasks.INLINE_BODIES


async def test_no_inline_fallback_still_skips_inside_loop(
    broker_down: dict[str, Any],
) -> None:
    queued = tasks.enqueue(
        tasks.send_notification_email,
        str(uuid.uuid4()),
        description="email",
        inline_fallback=False,
    )
    await tasks.drain_inline_tasks()

    assert queued is None
    assert broker_down["delivered"] == []


def test_enqueue_publish_wait_is_bounded() -> None:
    """Connect timeout is global; the fast-fail retry policy is per call."""
    conf = celery_app.conf
    assert conf.broker_transport_options["socket_connect_timeout"] <= 2
    assert conf.broker_connection_timeout <= 2
    # Worker/beat keep Celery's default publish and result-store retries.
    assert "task_publish_retry_policy" not in conf.changes
    assert "result_backend_transport_options" not in conf.changes

    task = MagicMock()
    assert tasks.enqueue(task, "abc", description="email") is True

    task.delay.assert_not_called()
    _, options = task.apply_async.call_args
    assert options["args"] == ("abc",)
    assert options["ignore_result"] is True  # no result-backend subscribe
    assert options["retry_policy"]["max_retries"] <= 1


# --------------------------------------------------------------------------- #
# The publish never blocks the event loop                                     #
# --------------------------------------------------------------------------- #
async def test_hanging_publish_does_not_block_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A publish that hangs 1 s (Redis down) must not stall other coroutines."""
    import time

    published: list[str] = []

    def _slow_publish(*args: Any, **kwargs: Any) -> None:
        time.sleep(1.0)
        published.append(kwargs["args"][0])

    task = MagicMock()
    task.apply_async.side_effect = _slow_publish

    ticks: list[float] = []

    async def _ticker() -> None:
        for _ in range(5):
            ticks.append(time.monotonic())
            await asyncio.sleep(0.05)

    start = time.monotonic()
    # Two publishes, like claim submit (fraud scoring + adjuster email).
    assert tasks.enqueue(task, "a", description="one", inline_fallback=False) is None
    assert tasks.enqueue(task, "b", description="two", inline_fallback=False) is None
    assert time.monotonic() - start < 0.2  # enqueue itself returns at once

    await _ticker()
    # The ticker ran its five steps while both publishes were still hanging.
    assert ticks[-1] - start < 0.8
    assert published == []

    await tasks.drain_inline_tasks()
    assert sorted(published) == ["a", "b"]


async def test_fallback_runs_on_the_callers_loop_not_the_publish_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    main_loop = asyncio.get_running_loop()
    main_thread = threading.get_ident()
    seen: dict[str, Any] = {}

    def _publish_fails(*args: Any, **kwargs: Any) -> None:
        seen["publish_thread"] = threading.get_ident()
        raise ConnectionError("redis down")

    async def _body(notification_id: str) -> bool:
        seen["loop"] = asyncio.get_running_loop()
        seen["body_thread"] = threading.get_ident()
        return True

    monkeypatch.setattr(tasks.send_notification_email, "apply_async", _publish_fails)
    monkeypatch.setitem(tasks.INLINE_BODIES, tasks.send_notification_email.name, _body)

    tasks.enqueue(tasks.send_notification_email, "n1", description="email")
    await tasks.drain_inline_tasks()

    assert seen["publish_thread"] != main_thread  # publish went off-loop
    assert seen["loop"] is main_loop  # fallback came back to the caller's loop
    assert seen["body_thread"] == main_thread


async def test_successful_publish_in_loop_runs_no_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def _body(notification_id: str) -> bool:
        calls.append(notification_id)
        return True

    task = MagicMock()
    task.name = tasks.send_notification_email.name
    monkeypatch.setitem(tasks.INLINE_BODIES, task.name, _body)

    tasks.enqueue(task, "n1", description="email")
    await tasks.drain_inline_tasks()

    task.apply_async.assert_called_once()
    assert task.apply_async.call_args.kwargs["ignore_result"] is True
    assert calls == []


async def test_publish_runs_on_dedicated_executor_threads() -> None:
    import threading

    names: list[str] = []
    task = MagicMock()
    task.apply_async.side_effect = lambda *a, **k: names.append(
        threading.current_thread().name
    )

    tasks.enqueue(task, "a", description="one", inline_fallback=False)
    await tasks.drain_inline_tasks()

    assert names and names[0].startswith(tasks.PUBLISH_THREAD_PREFIX)


async def test_shutdown_publish_executor_does_not_wait_and_is_recreated() -> None:
    import threading
    import time

    release = threading.Event()
    task = MagicMock()
    task.apply_async.side_effect = lambda *a, **k: release.wait(5)

    tasks.enqueue(task, "a", description="hung", inline_fallback=False)
    await asyncio.sleep(0.05)  # publish is now blocked in its thread

    start = time.monotonic()
    tasks.shutdown_publish_executor()
    assert time.monotonic() - start < 0.5
    release.set()
    await tasks.drain_inline_tasks(timeout=2)

    # A later enqueue gets a fresh executor.
    ok = MagicMock()
    tasks.enqueue(ok, "b", description="after", inline_fallback=False)
    await tasks.drain_inline_tasks(timeout=2)
    ok.apply_async.assert_called_once()


async def test_inline_fallbacks_are_capped_per_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    limit = 2
    monkeypatch.setattr(tasks, "INLINE_FALLBACK_LIMIT", limit)
    monkeypatch.setattr(tasks, "_inline_semaphores", weakref.WeakKeyDictionary())
    release = asyncio.Event()
    state = {"running": 0, "peak": 0, "done": 0}

    async def _body(notification_id: str) -> bool:
        state["running"] += 1
        state["peak"] = max(state["peak"], state["running"])
        await release.wait()
        state["running"] -= 1
        state["done"] += 1
        return True

    monkeypatch.setattr(tasks.send_notification_email, "apply_async", _broker_down)
    monkeypatch.setitem(tasks.INLINE_BODIES, tasks.send_notification_email.name, _body)

    for i in range(limit + 2):
        tasks.enqueue(tasks.send_notification_email, f"n{i}", description="email")
    for _ in range(100):  # let every publish fail and the bodies queue up
        if state["running"] == limit:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert state["running"] == limit
    assert state["peak"] == limit

    release.set()
    await tasks.drain_inline_tasks()
    assert state["peak"] == limit
    assert state["done"] == limit + 2
