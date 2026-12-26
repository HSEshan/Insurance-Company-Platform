"""Celery application, beat schedule, and task autodiscovery."""

from __future__ import annotations

from celery import Celery
from celery.schedules import crontab

from app.core.config import settings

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
    # Bound each broker connect attempt (default: OS TCP timeout, minutes against
    # an unreachable host). Retry counts stay at their defaults here; the API's
    # fast-fail publish policy is applied per call in ``tasks.enqueue``.
    broker_connection_timeout=2,
    broker_transport_options={"socket_connect_timeout": 2},
    beat_schedule={
        "sweep-notification-emails": {
            "task": "app.workers.tasks.sweep_notification_emails",
            "schedule": 180.0,
            "options": {"expires": 170},
        },
        # Specs §9 — times are UTC; fine for a local portfolio demo.
        # The server restarts every night at 09:00 UTC. A sweep cut off by it is not
        # retried until the next day, so this one runs well after the restart.
        "check-overdue-premiums": {
            "task": "app.workers.tasks.check_overdue_premiums",
            "schedule": crontab(hour=9, minute=30),
        },
        "cleanup-storage": {
            "task": "app.workers.tasks.cleanup_storage",
            "schedule": crontab(hour=2, minute=0),
        },
    },
)
