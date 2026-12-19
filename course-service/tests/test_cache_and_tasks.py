"""Lab 7 & Lab 8 tests: Cache-Aside with invalidation, Rate Limiting, Celery tasks, and coverage."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx2 as httpx
import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.core.config import Settings, get_settings
from src.domain.errors import ExternalServiceError
from src.domain.ports import CheckResult
from src.infrastructure.cache import InMemoryCacheAdapter, InMemoryRateLimiter
from src.infrastructure.checker import NoopChecker
from src.infrastructure.db.models import (
    IdempotencyRecord,
    OutboxEvent,
    ProcessedWebhook,
    SubmissionStatus,
)
from src.infrastructure.tasks import (
    TaskDeduplicator,
    cleanup_expired_records,
    execute_submission_check_once,
    process_submission_check,
    relay_outbox_events,
    set_task_deduplicator,
)
from src.web.app import create_app
from tests.conftest import make_auth_headers

pytestmark = pytest.mark.unit

COURSE_DESC = (
    "Учебный курс по Redis, кэшированию Cache-Aside, ограничению частоты запросов "
    "и асинхронным фоновым очередям Celery."
)


@pytest.mark.asyncio
async def test_cache_aside_hit_miss_invalidation_and_bypass_comparison(
    settings: Settings,
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Compare SQL query count with cache_enabled=True vs cache_enabled=False."""
    admin = make_auth_headers(settings, user_id=0, role="admin")
    teacher = make_auth_headers(settings, user_id=1, role="teacher")
    other_teacher = make_auth_headers(settings, user_id=2, role="teacher")
    student = make_auth_headers(settings, user_id=10, role="student")

    cached_app = create_app(
        settings.model_copy(update={"cache_enabled": True}),
        checker=NoopChecker(),
        session_factory=session_factory,
        engine=db_engine,
        cache=InMemoryCacheAdapter(),
        rate_limiter=InMemoryRateLimiter(),
    )
    bypass_app = create_app(
        settings.model_copy(update={"cache_enabled": False}),
        checker=NoopChecker(),
        session_factory=session_factory,
        engine=db_engine,
        rate_limiter=InMemoryRateLimiter(),
    )

    select_queries: list[str] = []

    def _on_sql(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _context: Any, _executemany: Any
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            select_queries.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _on_sql)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=cached_app), base_url="http://testserver"
        ) as cached_client:
            created = await cached_client.post(
                "/api/v1/courses",
                headers={**admin, "Idempotency-Key": str(uuid4())},
                json={
                    "title": "Кэширование с Redis и Cache-Aside",
                    "description": COURSE_DESC,
                    "professor_id": 1,
                    "status": "PUBLISHED",
                },
            )
            assert created.status_code == 201
            course_id = created.json()["id"]

            await cached_client.post(
                f"/api/v1/courses/{course_id}/students/10",
                headers={**admin, "Idempotency-Key": str(uuid4())},
            )

            # First read -> cache MISS, populates Redis/memory cache from DB
            select_queries.clear()
            first = await cached_client.get(f"/api/v1/courses/{course_id}", headers=student)
            assert first.status_code == 200
            assert first.headers["X-Cache"] == "MISS"
            assert len(select_queries) >= 1

            # Second read -> cache HIT, ZERO SQL queries executed!
            select_queries.clear()
            second = await cached_client.get(f"/api/v1/courses/{course_id}", headers=student)
            assert second.status_code == 200
            assert second.headers["X-Cache"] == "HIT"
            assert len(select_queries) == 0

            # RBAC still enforced on cache HIT (unrelated teacher gets 404)
            forbidden_hit = await cached_client.get(
                f"/api/v1/courses/{course_id}", headers=other_teacher
            )
            assert forbidden_hit.status_code == 404

            # Students list hits cache as well
            select_queries.clear()
            students_hit = await cached_client.get(
                f"/api/v1/courses/{course_id}/students", headers=teacher
            )
            assert students_hit.status_code == 200
            assert students_hit.headers["X-Cache"] == "HIT"
            assert students_hit.json()["student_ids"] == [10]
            assert len(select_queries) == 0

            # PATCH invalidates course cache -> next GET is MISS with new title
            updated = await cached_client.patch(
                f"/api/v1/courses/{course_id}",
                headers=teacher,
                json={"title": "Обновлённое название после инвалидации"},
            )
            assert updated.status_code == 200

            select_queries.clear()
            after_patch = await cached_client.get(f"/api/v1/courses/{course_id}", headers=teacher)
            assert after_patch.status_code == 200
            assert after_patch.headers["X-Cache"] == "MISS"
            assert after_patch.json()["title"] == "Обновлённое название после инвалидации"
            assert len(select_queries) >= 1

            # Unenroll invalidates students cache
            unenrolled = await cached_client.delete(
                f"/api/v1/courses/{course_id}/students/10", headers=admin
            )
            assert unenrolled.status_code == 204
            students_after = await cached_client.get(
                f"/api/v1/courses/{course_id}/students", headers=teacher
            )
            assert students_after.headers["X-Cache"] == "MISS"
            assert students_after.json()["student_ids"] == []

        # Compare with cache_enabled=False -> every GET bypasses cache and hits DB
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=bypass_app), base_url="http://testserver"
        ) as bypass_client:
            select_queries.clear()
            for _ in range(2):
                resp = await bypass_client.get(f"/api/v1/courses/{course_id}", headers=admin)
                assert resp.status_code == 200
                assert resp.headers["X-Cache"] == "BYPASS"
            assert len(select_queries) >= 2
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _on_sql)


@pytest.mark.asyncio
async def test_rate_limiting_middleware_returns_429_and_headers(
    settings: Settings,
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    limited_settings = settings.model_copy(
        update={
            "rate_limit_enabled": True,
            "rate_limit_requests": 3,
            "rate_limit_window_seconds": 60,
        }
    )
    limited_app = create_app(
        limited_settings,
        checker=NoopChecker(),
        session_factory=session_factory,
        engine=db_engine,
        rate_limiter=InMemoryRateLimiter(),
    )
    admin = make_auth_headers(limited_settings, user_id=0, role="admin")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=limited_app), base_url="http://testserver"
    ) as async_client:
        for expected_remaining in (2, 1, 0):
            resp = await async_client.get("/api/v1/courses", headers=admin)
            assert resp.status_code == 200
            assert resp.headers["X-RateLimit-Limit"] == "3"
            assert resp.headers["X-RateLimit-Remaining"] == str(expected_remaining)

        blocked = await async_client.get(
            "/api/v1/courses",
            headers={**admin, "X-Request-ID": "req-rate-limit"},
        )
        assert blocked.status_code == 429
        assert blocked.headers["content-type"].startswith("application/problem+json")
        assert blocked.headers["X-Request-ID"] == "req-rate-limit"
        assert int(blocked.headers["Retry-After"]) >= 1
        assert blocked.json()["code"] == "RATE_LIMIT_EXCEEDED"

        # Healthcheck is exempt from API rate limiting
        health = await async_client.get("/service/")
        assert health.status_code == 200


@pytest.mark.asyncio
async def test_assignment_crud_put_course_and_validation_error(
    client: httpx.AsyncClient, settings: Settings
) -> None:
    admin = make_auth_headers(settings, user_id=0, role="admin")
    teacher = make_auth_headers(settings, user_id=1, role="teacher")

    # Validation error (title too short) -> 422 ProblemDetail
    bad = await client.post(
        "/api/v1/courses",
        headers={**admin, "Idempotency-Key": str(uuid4())},
        json={"title": "short", "description": "short", "professor_id": 1},
    )
    assert bad.status_code == 422
    assert bad.json()["code"] == "VALIDATION_ERROR"

    course = (
        await client.post(
            "/api/v1/courses",
            headers={**admin, "Idempotency-Key": str(uuid4())},
            json={
                "title": "Полный цикл CRUD заданий и PUT",
                "description": COURSE_DESC,
                "professor_id": 1,
                "status": "PUBLISHED",
            },
        )
    ).json()
    course_id = course["id"]

    # PUT missing required fields -> 409
    bad_put = await client.put(
        f"/api/v1/courses/{course_id}", headers=admin, json={"title": "Только новое название курса"}
    )
    assert bad_put.status_code == 409

    # Full PUT succeeds
    good_put = await client.put(
        f"/api/v1/courses/{course_id}",
        headers=admin,
        json={
            "title": "Заменённое полное название курса",
            "description": COURSE_DESC,
            "professor_id": 1,
            "status": "PUBLISHED",
        },
    )
    assert good_put.status_code == 200

    # Create, list, PATCH, PUT, DELETE assignment
    assignment = (
        await client.post(
            f"/api/v1/courses/{course_id}/assignments",
            headers={**teacher, "Idempotency-Key": str(uuid4())},
            json={
                "title": "Лаба 7: Redis",
                "description": "Добавьте Cache-Aside, Rate Limiting и Celery-задачи.",
                "status": "DRAFT",
                "max_attempts": 3,
            },
        )
    ).json()
    assignment_id = assignment["id"]

    listed = await client.get(f"/api/v1/courses/{course_id}/assignments", headers=teacher)
    assert listed.status_code == 200
    assert listed.json()["pagination"]["total"] == 1

    patched_a = await client.patch(
        f"/api/v1/assignments/{assignment_id}", headers=teacher, json={"status": "PUBLISHED"}
    )
    assert patched_a.status_code == 200
    assert patched_a.json()["status"] == "PUBLISHED"

    replaced_a = await client.put(
        f"/api/v1/assignments/{assignment_id}",
        headers=teacher,
        json={
            "title": "Лаба 7-8: Финал",
            "description": "Полное описание задания для проверки PUT.",
            "status": "PUBLISHED",
            "max_attempts": 5,
        },
    )
    assert replaced_a.status_code == 200
    assert replaced_a.json()["max_attempts"] == 5

    deleted_a = await client.delete(f"/api/v1/assignments/{assignment_id}", headers=teacher)
    assert deleted_a.status_code == 204


def test_celery_submission_task_deduplication_and_bounded_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lab 7: verify Celery task works in eager mode without Redis, retries, and deduplicates."""
    dedup = TaskDeduplicator(redis_url=None)
    set_task_deduplicator(dedup)
    sub_id = str(uuid4())
    idem_key = str(uuid4())

    # 1. Core idempotent unit: duplicate key is skipped, failed attempt releases lock
    calls = 0

    def flaky_checker(_sid: UUID, _code: str, _lang: str) -> CheckResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ExternalServiceError("transient 503")
        return CheckResult(status=SubmissionStatus.COMPLETED, job_id="job-7", result={"ok": True})

    with pytest.raises(ExternalServiceError):
        execute_submission_check_once(
            submission_id=sub_id,
            source_code="print(1)",
            language="python",
            idempotency_key=idem_key,
            deduplicator=dedup,
            checker_fn=flaky_checker,
        )

    # Lock was released on failure, so retry succeeds
    ok = execute_submission_check_once(
        submission_id=sub_id,
        source_code="print(1)",
        language="python",
        idempotency_key=idem_key,
        deduplicator=dedup,
        checker_fn=flaky_checker,
    )
    assert ok["status"] == "COMPLETED"
    assert ok["job_id"] == "job-7"

    # Re-running same idempotency_key is skipped without invoking checker again
    duplicate = execute_submission_check_once(
        submission_id=sub_id,
        source_code="print(1)",
        language="python",
        idempotency_key=idem_key,
        deduplicator=dedup,
        checker_fn=flaky_checker,
    )
    assert duplicate["status"] == "duplicate_skipped"
    assert calls == 2

    # 2. Celery task .apply() in eager mode with bounded retries exhaustion -> FAILED
    dedup.reset_memory()
    attempts = 0

    def always_down(_settings: Settings, **_kwargs: Any) -> CheckResult | None:
        nonlocal attempts
        attempts += 1
        raise ExternalServiceError("plagiarism down")

    monkeypatch.setattr("src.infrastructure.tasks._run_checker_sync", always_down)
    monkeypatch.setattr(
        "src.infrastructure.tasks.get_settings",
        lambda: Settings(celery_max_retries=2, celery_retry_backoff_seconds=1),
    )

    eager_result = process_submission_check.apply(
        args=[str(uuid4()), "x = 1", "python", str(uuid4())]
    )
    assert eager_result.result["status"] == "FAILED"
    assert attempts == 3  # 1 initial attempt + 2 retries


@pytest.mark.asyncio
async def test_celery_outbox_and_cleanup_tasks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    """Verify periodic Celery tasks drain outbox_events and purge stale records."""
    old_ts = datetime.now(UTC) - timedelta(hours=48)
    async with session_factory() as session:
        session.add(
            OutboxEvent(
                aggregate_type="course",
                aggregate_id=str(uuid4()),
                event_type="course.created",
                payload={"demo": True},
            )
        )
        session.add(
            IdempotencyRecord(
                key=str(uuid4()),
                actor_id=0,
                operation="create-course",
                request_hash="0" * 64,
                resource_type="course",
                resource_id=str(uuid4()),
                created_at=old_ts,
            )
        )
        session.add(ProcessedWebhook(event_id="old-webhook-1", processed_at=old_ts))
        await session.commit()

    get_settings.cache_clear()
    monkeypatch.setattr("src.infrastructure.tasks.get_settings", lambda: settings)

    # Run periodic tasks directly via synchronous Celery wrappers in thread
    import asyncio

    relay_res = await asyncio.to_thread(
        lambda: relay_outbox_events.apply(kwargs={"batch_size": 10}).result
    )
    assert relay_res == {"dispatched": 1}

    cleanup_res = await asyncio.to_thread(
        lambda: cleanup_expired_records.apply(kwargs={"retention_hours": 24}).result
    )
    assert cleanup_res == {"removed_idempotency": 1, "removed_webhooks": 1}


@pytest.mark.asyncio
async def test_submission_dispatches_to_broker_when_configured(
    settings: Settings,
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """When a task dispatcher (broker) is configured, API enqueues work instead of inline check."""
    dispatched: list[tuple[UUID, str, str, str]] = []

    class RecordingDispatcher:
        def enqueue_submission_check(
            self,
            *,
            submission_id: UUID,
            source_code: str,
            language: str,
            idempotency_key: str,
        ) -> None:
            dispatched.append((submission_id, source_code, language, idempotency_key))

    broker_app = create_app(
        settings,
        checker=NoopChecker(),
        session_factory=session_factory,
        engine=db_engine,
        task_dispatcher=RecordingDispatcher(),
    )
    admin = make_auth_headers(settings, user_id=0, role="admin")
    teacher = make_auth_headers(settings, user_id=1, role="teacher")
    student = make_auth_headers(settings, user_id=10, role="student")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=broker_app), base_url="http://testserver"
    ) as async_client:
        course = (
            await async_client.post(
                "/api/v1/courses",
                headers={**admin, "Idempotency-Key": str(uuid4())},
                json={
                    "title": "Брокерная отправка задач в Celery",
                    "description": COURSE_DESC,
                    "professor_id": 1,
                    "status": "PUBLISHED",
                },
            )
        ).json()
        await async_client.post(
            f"/api/v1/courses/{course['id']}/students/10",
            headers={**admin, "Idempotency-Key": str(uuid4())},
        )
        assignment = (
            await async_client.post(
                f"/api/v1/courses/{course['id']}/assignments",
                headers={**teacher, "Idempotency-Key": str(uuid4())},
                json={
                    "title": "Задание с очередью Celery",
                    "description": "Проверка отправки фоновой задачи в брокер при сдаче решения.",
                    "status": "PUBLISHED",
                },
            )
        ).json()
        sub_idem = str(uuid4())
        sub = await async_client.post(
            "/api/v1/submissions",
            headers={**student, "Idempotency-Key": sub_idem},
            json={
                "assignment_id": assignment["id"],
                "language": "python",
                "source_code": "print('via broker')",
            },
        )
        assert sub.status_code == 201
        assert sub.json()["status"] == "PENDING"
        assert len(dispatched) == 1
        assert str(dispatched[0][0]) == sub.json()["id"]
        assert dispatched[0][3] == sub_idem
