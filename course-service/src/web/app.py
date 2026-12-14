"""Application factory for local development, tests, and deployment."""

import logging
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.core.config import Settings, get_settings
from src.domain.errors import DomainError
from src.infrastructure.checker import HttpPlagiarismChecker, NoopChecker
from src.infrastructure.db.session import create_session_factory
from src.infrastructure.db.uow import SqlAlchemyUnitOfWork
from src.web.routers import (
    api_router,
    handle_domain_error,
    handle_http_error,
    handle_validation_error,
    service_router,
)
from src.web.request_context import request_id_var

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    checker=None,
    session_factory=None,
    engine=None,
) -> FastAPI:
    settings = settings or get_settings()
    owns_engine = engine is None
    owns_checker = checker is None
    if session_factory is None:
        engine, session_factory = create_session_factory(settings)
    checker = checker or (
        HttpPlagiarismChecker(settings) if settings.checker_base_url else NoopChecker()
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger.info("Course service started")
        yield
        if owns_checker and hasattr(checker, "aclose"):
            await checker.aclose()
        if owns_engine and engine is not None:
            await engine.dispose()
        logger.info("Course service stopped")

    app = FastAPI(
        **settings.app.model_dump(),
        lifespan=lifespan,
        openapi_tags=[
            {"name": "courses", "description": "Course and enrollment management."},
            {"name": "assignments", "description": "Course assignment management."},
            {"name": "submissions", "description": "Student code submissions and status."},
            {"name": "reviews", "description": "Teacher feedback and final grades."},
            {"name": "integrations", "description": "Signed callbacks from external services."},
        ],
    )
    app.state.settings = settings
    app.state.session_factory = session_factory
    app.state.unit_of_work_factory = lambda: SqlAlchemyUnitOfWork(session_factory)
    app.state.checker = checker

    app.add_exception_handler(DomainError, handle_domain_error)
    app.add_exception_handler(StarletteHTTPException, handle_http_error)
    app.add_exception_handler(RequestValidationError, handle_validation_error)

    @app.middleware("http")
    async def request_correlation(request: Request, call_next):
        supplied = request.headers.get("X-Request-ID", "")
        valid = supplied and len(supplied) <= 128 and all(
            char.isalnum() or char in "-_.:" for char in supplied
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
