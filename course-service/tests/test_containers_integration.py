"""Lab 8 integration tests powered by testcontainers (real PostgreSQL + real Redis)."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import httpx2 as httpx
import pytest
from alembic import command
from alembic.config import Config
from testcontainers.community.postgres import PostgresContainer  # type: ignore[import-untyped]
from testcontainers.community.redis import RedisContainer  # type: ignore[import-untyped]

from src.application.course_service import CourseService
from src.core.config import Settings
from src.domain.errors import ConflictError
from src.infrastructure.cache import RedisCacheAdapter, RedisRateLimiter
from src.infrastructure.checker import NoopChecker
from src.infrastructure.db.models import Course, CourseStatus
from src.infrastructure.db.session import create_session_factory
from src.infrastructure.db.uow import SqlAlchemyUnitOfWork
from src.infrastructure.tasks import TaskDeduplicator
from src.web.app import create_app
from src.web.auth import Actor
from src.web.schemas import CourseCreate
from tests.conftest import make_auth_headers

COURSE_DESC = (
    "Интеграционный тест на реальных контейнерах PostgreSQL 16 и Redis 7 через testcontainers."
)


def _run_alembic_upgrade(database_url: str) -> None:
    root = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(root / "migrations"))
    alembic_cfg.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(alembic_cfg, "head")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_postgres_container_alembic_and_optimistic_lock() -> None:
    """Spin up PostgreSQL 16 via testcontainers, run Alembic migrations, and verify UoW."""
    with PostgresContainer("postgres:16-alpine") as pg:
        sync_url = pg.get_connection_url()
        async_url = sync_url.replace("postgresql+psycopg2://", "postgresql+asyncpg://").replace(
            "postgresql://", "postgresql+asyncpg://"
        )
        # Run Alembic migrations against fresh PostgreSQL database
        import asyncio

        await asyncio.to_thread(_run_alembic_upgrade, async_url)

        settings = Settings(database_url=async_url, cache_enabled=False, rate_limit_enabled=False)
        engine, session_factory = create_session_factory(settings)
        try:
            uow_factory = lambda: SqlAlchemyUnitOfWork(session_factory)  # noqa: E731
            service = CourseService(uow_factory)
            admin = Actor(user_id=0, role="admin")
            course, created = await service.create_course(
                admin,
                CourseCreate(
                    title="PostgreSQL интеграционный курс",
                    description=COURSE_DESC,
                    professor_id=1,
                    status=CourseStatus.PUBLISHED,
                ),
                str(uuid4()),
            )
            assert created is True

            # Verify optimistic locking (StaleDataError -> ConflictError 409) on real Postgres
            async with uow_factory() as uow1, uow_factory() as uow2:
                c1 = await uow1.courses.get(course.id)
                c2 = await uow2.courses.get(course.id)
                assert isinstance(c1, Course) and isinstance(c2, Course)
                c1.title = "Первое обновление в Postgres"
                await uow1.commit()
                c2.title = "Конфликтное обновление в Postgres"
                with pytest.raises(ConflictError) as exc_info:
                    await uow2.commit()
                assert exc_info.value.code == "CONCURRENT_MODIFICATION"
        finally:
            await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_redis_container_cache_aside_ratelimit_and_task_dedup(tmp_path: Path) -> None:
    """Spin up Redis 7 via testcontainers and verify cache, rate limit, and dedup."""
    with RedisContainer("redis:7-alpine") as redis_container:
        host = redis_container.get_container_host_ip()
        port = redis_container.get_exposed_port(6379)
        redis_url = f"redis://{host}:{port}/0"

        # 1. Verify TaskDeduplicator SET NX EX against real Redis
        dedup = TaskDeduplicator(redis_url=redis_url)
        key = f"job-{uuid4()}"
        assert dedup.acquire(key, ttl_seconds=60) is True
        assert dedup.acquire(key, ttl_seconds=60) is False
        dedup.release(key)
        assert dedup.acquire(key, ttl_seconds=60) is True

        # 2. Verify RedisCacheAdapter and RedisRateLimiter with full FastAPI app
        db_url = f"sqlite+aiosqlite:///{tmp_path / 'redis_int.db'}"
        settings = Settings(
            database_url=db_url,
            redis_url=redis_url,
            cache_enabled=True,
            rate_limit_enabled=True,
            rate_limit_requests=4,
            rate_limit_window_seconds=60,
        )
        engine, session_factory = create_session_factory(settings)
        from src.infrastructure.db.models import Base

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        cache = RedisCacheAdapter.from_url(redis_url)
        limiter = RedisRateLimiter.from_url(redis_url)
        app = create_app(
            settings,
            checker=NoopChecker(),
            session_factory=session_factory,
            engine=engine,
            cache=cache,
            rate_limiter=limiter,
        )
        admin = make_auth_headers(settings, user_id=0, role="admin")
        try:
            assert await cache.ping() is True
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as async_client:
                health = await async_client.get("/service/")
                assert health.status_code == 200
                assert health.json()["cache"] == "redis_ok"

                # Req 1: create course
                created = await async_client.post(
                    "/api/v1/courses",
                    headers={**admin, "Idempotency-Key": str(uuid4())},
                    json={
                        "title": "Redis Testcontainers Cache Test",
                        "description": COURSE_DESC,
                        "professor_id": 1,
                        "status": "PUBLISHED",
                    },
                )
                assert created.status_code == 201
                course_id = created.json()["id"]

                # Req 2: first GET -> MISS
                r1 = await async_client.get(f"/api/v1/courses/{course_id}", headers=admin)
                assert r1.status_code == 200
                assert r1.headers["X-Cache"] == "MISS"

                # Req 3: second GET -> HIT (served from real Redis)
                r2 = await async_client.get(f"/api/v1/courses/{course_id}", headers=admin)
                assert r2.status_code == 200
                assert r2.headers["X-Cache"] == "HIT"

                # Req 4: PATCH -> invalidates Redis key
                r3 = await async_client.patch(
                    f"/api/v1/courses/{course_id}",
                    headers=admin,
                    json={"title": "Обновлено и инвалидировано в Redis"},
                )
                assert r3.status_code == 200

                # Req 5: exceeds rate_limit_requests=4 -> 429 from Redis Lua limiter!
                r4 = await async_client.get(f"/api/v1/courses/{course_id}", headers=admin)
                assert r4.status_code == 429
                assert r4.json()["code"] == "RATE_LIMIT_EXCEEDED"
        finally:
            await cache.aclose()
            await limiter.aclose()
            await engine.dispose()
