"""Celery application, beat schedule, and task autodiscovery."""

from __future__ import annotations

from celery import Celery
from celery.schedules import crontab

from app.core.config import settings

# One retry, 0.2s apart: bounds how long a publish can block when Redis is down.
_FAST_FAIL_RETRY = {
    "max_retries": 1,
    "interval_start": 0,
    "interval_step": 0.2,
    "interval_max": 0.2,
}

celery_app = Celery(
    "insureco",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=[
        "app.workers.tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    # Prefer visibility over fire-and-forget while demos are short-lived.
    task_track_started=True,
    worker_prefetch_multiplier=1,
    # The API publishes from inside its event loop, so a down/unreachable Redis
    # must fail fast and let ``enqueue`` fall back instead of stalling requests.
    # ``delay()`` first subscribes to the result backend (default: 20 retries
    # 1s apart, ~60s against an unreachable host), then publishes to the broker.
    broker_connection_timeout=2,
    broker_transport_options={"socket_connect_timeout": 2},
    redis_socket_connect_timeout=2,
    result_backend_transport_options={"retry_policy": _FAST_FAIL_RETRY},
    task_publish_retry_policy=_FAST_FAIL_RETRY,
    beat_schedule={
        # Specs §9 — times are UTC; fine for a local portfolio demo.
        "check-overdue-premiums": {
            "task": "app.workers.tasks.check_overdue_premiums",
            "schedule": crontab(hour=9, minute=0),
        },
        "cleanup-storage": {
            "task": "app.workers.tasks.cleanup_storage",
            "schedule": crontab(hour=2, minute=0),
        },
    },
)
