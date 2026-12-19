"""Application factory for local development, tests, and deployment."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.core.config import Settings, get_settings
from src.domain.errors import DomainError
from src.domain.ports import CachePort, Checker, RateLimiterPort, SubmissionTaskDispatcher
from src.infrastructure.cache import (
    InMemoryCacheAdapter,
    InMemoryRateLimiter,
    NoopCacheAdapter,
    NoopRateLimiter,
    RedisCacheAdapter,
    RedisRateLimiter,
)
from src.infrastructure.checker import HttpPlagiarismChecker, NoopChecker
from src.infrastructure.db.session import create_session_factory
from src.infrastructure.db.uow import SqlAlchemyUnitOfWork
from src.infrastructure.tasks import CelerySubmissionDispatcher
from src.web.request_context import request_id_var
from src.web.routers import (
    _problem,
    api_router,
    handle_domain_error,
    handle_http_error,
    handle_validation_error,
    service_router,
)

logger = logging.getLogger(__name__)


def _build_cache(settings: Settings) -> CachePort:
    if not settings.cache_enabled:
        return NoopCacheAdapter()
    if settings.redis_url:
        return RedisCacheAdapter.from_url(settings.redis_url)
    return InMemoryCacheAdapter()


def _build_rate_limiter(settings: Settings) -> RateLimiterPort:
    if not settings.rate_limit_enabled:
        return NoopRateLimiter()
    if settings.redis_url:
        return RedisRateLimiter.from_url(settings.redis_url)
    return InMemoryRateLimiter()


def _build_task_dispatcher(settings: Settings) -> SubmissionTaskDispatcher | None:
    if not settings.celery_task_always_eager and settings.celery_broker_url.startswith(
        ("redis://", "rediss://", "amqp://")
    ):
        return CelerySubmissionDispatcher()
    return None


def _rate_limit_bucket(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if auth:
        digest = hashlib.sha256(auth.encode("utf-8")).hexdigest()[:16]
        return f"auth:{digest}"
    client_host = request.client.host if request.client else "unknown"
    return f"ip:{client_host}"


def create_app(
    settings: Settings | None = None,
    *,
    checker: Checker | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    engine: AsyncEngine | None = None,
    cache: CachePort | None = None,
    rate_limiter: RateLimiterPort | None = None,
    task_dispatcher: SubmissionTaskDispatcher | None = None,
) -> FastAPI:
    resolved_settings = settings or get_settings()
    owns_engine = engine is None and session_factory is None
    owns_checker = checker is None
    owns_cache = cache is None
    owns_rate_limiter = rate_limiter is None

    if session_factory is None:
        engine, session_factory = create_session_factory(resolved_settings)
    resolved_checker: Checker = checker or (
        HttpPlagiarismChecker(resolved_settings)
        if resolved_settings.checker_base_url
        else NoopChecker()
    )
    resolved_cache: CachePort = cache if cache is not None else _build_cache(resolved_settings)
    resolved_rate_limiter: RateLimiterPort = (
        rate_limiter if rate_limiter is not None else _build_rate_limiter(resolved_settings)
    )
    resolved_task_dispatcher: SubmissionTaskDispatcher | None = (
        task_dispatcher
        if task_dispatcher is not None
        else _build_task_dispatcher(resolved_settings)
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        logger.info("Course service started")
        yield
        if owns_checker and isinstance(resolved_checker, HttpPlagiarismChecker):
            await resolved_checker.aclose()
        if owns_cache and isinstance(resolved_cache, RedisCacheAdapter):
            await resolved_cache.aclose()
        if owns_rate_limiter and isinstance(resolved_rate_limiter, RedisRateLimiter):
            await resolved_rate_limiter.aclose()
        if owns_engine and engine is not None:
            await engine.dispose()
        logger.info("Course service stopped")

    app = FastAPI(
        **resolved_settings.app.model_dump(),
        lifespan=lifespan,
        openapi_tags=[
            {"name": "service", "description": "Service health and diagnostics."},
            {"name": "courses", "description": "Course and enrollment management."},
            {"name": "assignments", "description": "Course assignment management."},
            {"name": "submissions", "description": "Student code submissions and status."},
            {"name": "reviews", "description": "Teacher feedback and final grades."},
            {"name": "integrations", "description": "Signed callbacks from external services."},
        ],
    )
    app.state.settings = resolved_settings
    app.state.session_factory = session_factory
    app.state.unit_of_work_factory = lambda: SqlAlchemyUnitOfWork(session_factory)
    app.state.checker = resolved_checker
    app.state.cache = resolved_cache
    app.state.rate_limiter = resolved_rate_limiter
    app.state.task_dispatcher = resolved_task_dispatcher

    app.add_exception_handler(DomainError, handle_domain_error)
    app.add_exception_handler(StarletteHTTPException, handle_http_error)
    app.add_exception_handler(RequestValidationError, handle_validation_error)

    @app.middleware("http")
    async def rate_limit_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if not request.url.path.startswith("/api/v1"):
            return await call_next(request)
        outcome = await resolved_rate_limiter.check(
            _rate_limit_bucket(request),
            limit=resolved_settings.rate_limit_requests,
            window_seconds=resolved_settings.rate_limit_window_seconds,
        )
        headers = {
            "X-RateLimit-Limit": str(outcome.limit),
            "X-RateLimit-Remaining": str(outcome.remaining),
        }
        if not outcome.allowed:
            headers["Retry-After"] = str(outcome.retry_after)
            return _problem(
                request,
                "RATE_LIMIT_EXCEEDED",
                "Too many requests, please retry later",
                429,
                headers=headers,
            )
        response = await call_next(request)
        for name, value in headers.items():
            response.headers[name] = value
        return response

    @app.middleware("http")
    async def request_correlation(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        supplied = request.headers.get("X-Request-ID", "")
        valid = (
            bool(supplied)
            and len(supplied) <= 128
            and all(char.isalnum() or char in "-_.:" for char in supplied)
        )
        request_id = supplied if valid else str(uuid4())
        request.state.request_id = request_id
        token = request_id_var.set(request_id)
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            request_id_var.reset(token)

    app.include_router(service_router)
    app.include_router(api_router)
    return app
