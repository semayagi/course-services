"""Celery application configured from environment variables (Redis or memory fallback)."""

from __future__ import annotations

from celery import Celery

from src.core.config import Settings, get_settings


def create_celery_app(settings: Settings | None = None) -> Celery:
    cfg = settings or get_settings()
    app = Celery(
        "course_service",
        broker=cfg.celery_broker_url,
        backend=cfg.celery_result_backend,
        include=["src.infrastructure.tasks"],
    )
    app.conf.update(
        task_always_eager=cfg.celery_task_always_eager,
        task_eager_propagates=False,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        beat_schedule={
            "relay-outbox-events": {
                "task": "course_service.relay_outbox_events",
                "schedule": 30.0,
                "kwargs": {"batch_size": 50},
            },
            "cleanup-expired-records": {
                "task": "course_service.cleanup_expired_records",
                "schedule": 3600.0,
                "kwargs": {"retention_hours": cfg.idempotency_retention_hours},
            },
        },
    )
    return app


celery_app = create_celery_app()
