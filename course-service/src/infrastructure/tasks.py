"""Celery background tasks with bounded retries and idempotent deduplication."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import redis
from celery import Task
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from src.application.outbox_relay import OutboxRelay
from src.core.config import Settings, get_settings
from src.domain.errors import ExternalServiceError
from src.domain.ports import CheckResult
from src.infrastructure.celery_app import celery_app
from src.infrastructure.checker import HttpPlagiarismChecker, NoopChecker
from src.infrastructure.db.models import OutboxEvent, SubmissionStatus
from src.infrastructure.db.session import create_session_factory
from src.infrastructure.db.uow import SqlAlchemyUnitOfWork

logger = logging.getLogger(__name__)


class TaskDeduplicator:
    """Prevents duplicate task execution using Redis SET NX EX or an in-memory fallback."""

    def __init__(self, redis_url: str | None = None) -> None:
        self._redis_url = redis_url
        self._client: redis.Redis | None = (
            redis.from_url(
                redis_url,
                encoding="utf-8",
                decode_responses=True,
                socket_connect_timeout=1.0,
                socket_timeout=1.0,
            )
            if redis_url
            else None
        )
        self._memory: dict[str, float] = {}
        self._lock = threading.Lock()

    def acquire(self, key: str, *, ttl_seconds: int = 3600) -> bool:
        """Atomically claim ``key``. Returns False if already processed or in-flight."""
        namespaced = f"celery:dedup:{key}"
        if self._client is not None:
            try:
                return bool(self._client.set(namespaced, "1", nx=True, ex=ttl_seconds))
            except RedisError as error:
                logger.warning("Redis dedup acquire failed for %s: %s", key, error)
        now = time.monotonic()
        with self._lock:
            expires_at = self._memory.get(namespaced)
            if expires_at is not None and now < expires_at:
                return False
            self._memory[namespaced] = now + ttl_seconds
            return True

    def release(self, key: str) -> None:
        """Release ``key`` so a failed attempt can be retried."""
        namespaced = f"celery:dedup:{key}"
        if self._client is not None:
            try:
                self._client.delete(namespaced)
            except RedisError as error:
                logger.warning("Redis dedup release failed for %s: %s", key, error)
        with self._lock:
            self._memory.pop(namespaced, None)

    def reset_memory(self) -> None:
        with self._lock:
            self._memory.clear()


_default_deduplicator = TaskDeduplicator(get_settings().redis_url)


def get_task_deduplicator() -> TaskDeduplicator:
    return _default_deduplicator


def set_task_deduplicator(deduplicator: TaskDeduplicator) -> None:
    global _default_deduplicator  # noqa: PLW0603
    _default_deduplicator = deduplicator


class _LoggingOutboxPublisher:
    async def publish(self, event: OutboxEvent) -> None:
        logger.info(
            "Published outbox event id=%s type=%s aggregate=%s:%s",
            event.id,
            event.event_type,
            event.aggregate_type,
            event.aggregate_id,
        )


def _run_checker_sync(
    settings: Settings, *, submission_id: UUID, source_code: str, language: str
) -> CheckResult | None:
    async def _execute() -> CheckResult | None:
        checker = HttpPlagiarismChecker(settings) if settings.checker_base_url else NoopChecker()
        try:
            return await checker.check(
                submission_id=submission_id, source_code=source_code, language=language
            )
        finally:
            if isinstance(checker, HttpPlagiarismChecker):
                await checker.aclose()

    return asyncio.run(_execute())


def execute_submission_check_once(
    *,
    submission_id: str,
    source_code: str,
    language: str,
    idempotency_key: str,
    deduplicator: TaskDeduplicator,
    checker_fn: Callable[[UUID, str, str], CheckResult | None],
    dedup_ttl_seconds: int = 3600,
) -> dict[str, Any]:
    """Core idempotent execution unit shared by the Celery task and unit tests."""
    dedup_key = f"submission-check:{idempotency_key}"
    if not deduplicator.acquire(dedup_key, ttl_seconds=dedup_ttl_seconds):
        logger.info("Skipping duplicate submission check task key=%s", idempotency_key)
        return {
            "status": "duplicate_skipped",
            "submission_id": submission_id,
            "idempotency_key": idempotency_key,
        }
    try:
        result = checker_fn(UUID(submission_id), source_code, language)
    except Exception:
        deduplicator.release(dedup_key)
        raise
    if result is None:
        return {
            "status": SubmissionStatus.SUBMITTED.value,
            "submission_id": submission_id,
            "job_id": None,
            "result": None,
        }
    return {
        "status": result.status.value,
        "submission_id": submission_id,
        "job_id": result.job_id,
        "result": result.result,
    }


async def _persist_submission_outcome_async(
    settings: Settings,
    submission_id: str,
    *,
    status: SubmissionStatus,
    job_id: str | None = None,
    result: dict[str, Any] | None = None,
) -> None:
    engine, session_factory = create_session_factory(settings)
    try:
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            stored = await uow.submissions.get(UUID(submission_id))
            if stored is not None and stored.status == SubmissionStatus.PENDING:
                stored.status = status
                if job_id is not None:
                    stored.checker_job_id = job_id
                if result is not None:
                    stored.checker_result = result
                await uow.commit()
    except SQLAlchemyError as error:
        logger.debug("Skipping DB update for submission %s: %s", submission_id, error)
    finally:
        await engine.dispose()


def _persist_submission_outcome(
    settings: Settings,
    submission_id: str,
    *,
    status: SubmissionStatus,
    job_id: str | None = None,
    result: dict[str, Any] | None = None,
) -> None:
    asyncio.run(
        _persist_submission_outcome_async(
            settings,
            submission_id,
            status=status,
            job_id=job_id,
            result=result,
        )
    )


@celery_app.task(  # type: ignore[untyped-decorator]
    bind=True,
    name="course_service.process_submission_check",
    max_retries=3,
    default_retry_delay=2,
)
def process_submission_check(
    self: Task[Any, Any],
    submission_id: str,
    source_code: str,
    language: str,
    idempotency_key: str,
) -> dict[str, Any]:
    """Submit code to plagiarism-service with bounded retries and deduplication."""
    settings = get_settings()
    deduplicator = get_task_deduplicator()

    def _call_checker(sub_id: UUID, code: str, lang: str) -> CheckResult | None:
        return _run_checker_sync(settings, submission_id=sub_id, source_code=code, language=lang)

    try:
        outcome = execute_submission_check_once(
            submission_id=submission_id,
            source_code=source_code,
            language=language,
            idempotency_key=idempotency_key,
            deduplicator=deduplicator,
            checker_fn=_call_checker,
            dedup_ttl_seconds=settings.celery_task_dedup_ttl_seconds,
        )
    except (ExternalServiceError, OSError) as error:
        if self.request.retries >= settings.celery_max_retries:
            logger.error(
                "Exhausted retries for submission %s after error: %s", submission_id, error
            )
            _persist_submission_outcome(
                settings,
                submission_id,
                status=SubmissionStatus.FAILED,
                result={"error": "CHECKER_UNAVAILABLE"},
            )
            return {
                "status": SubmissionStatus.FAILED.value,
                "submission_id": submission_id,
                "error": str(error),
            }
        countdown = settings.celery_retry_backoff_seconds * (2**self.request.retries)
        raise self.retry(
            exc=error,
            countdown=countdown,
            max_retries=settings.celery_max_retries,
        ) from error

    if outcome.get("status") != "duplicate_skipped":
        _persist_submission_outcome(
            settings,
            submission_id,
            status=SubmissionStatus(outcome["status"]),
            job_id=outcome.get("job_id"),
            result=outcome.get("result"),
        )
    return outcome


class CelerySubmissionDispatcher:
    """Enqueues submission checks to Celery when an external broker is configured."""

    def enqueue_submission_check(
        self,
        *,
        submission_id: UUID,
        source_code: str,
        language: str,
        idempotency_key: str,
    ) -> None:
        process_submission_check.delay(
            str(submission_id),
            source_code,
            language,
            idempotency_key,
        )


async def _relay_outbox_async(settings: Settings, batch_size: int) -> int:
    engine, session_factory = create_session_factory(settings)
    try:
        relay = OutboxRelay(
            lambda: SqlAlchemyUnitOfWork(session_factory),
            _LoggingOutboxPublisher(),
        )
        return await relay.relay_once(batch_size=batch_size)
    finally:
        await engine.dispose()


@celery_app.task(name="course_service.relay_outbox_events")  # type: ignore[untyped-decorator]
def relay_outbox_events(batch_size: int = 50) -> dict[str, int]:
    """Periodic task draining pending Transactional Outbox events."""
    settings = get_settings()
    dispatched = asyncio.run(_relay_outbox_async(settings, batch_size))
    return {"dispatched": dispatched}


async def _cleanup_expired_async(settings: Settings, retention_hours: int) -> dict[str, int]:
    cutoff = datetime.now(UTC) - timedelta(hours=retention_hours)
    engine, session_factory = create_session_factory(settings)
    try:
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            removed_idempotency = await uow.idempotency.delete_older_than(cutoff)
            removed_webhooks = await uow.webhooks.delete_older_than(cutoff)
            await uow.commit()
            return {
                "removed_idempotency": removed_idempotency,
                "removed_webhooks": removed_webhooks,
            }
    finally:
        await engine.dispose()


@celery_app.task(name="course_service.cleanup_expired_records")  # type: ignore[untyped-decorator]
def cleanup_expired_records(retention_hours: int = 24) -> dict[str, int]:
    """Periodic housekeeping task pruning old idempotency and webhook records."""
    settings = get_settings()
    return asyncio.run(_cleanup_expired_async(settings, retention_hours))
