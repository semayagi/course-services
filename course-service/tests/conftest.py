"""Shared pytest fixtures for async API, DB, and integration tests."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.core.config import Settings
from src.infrastructure.checker import NoopChecker
from src.infrastructure.db.models import Base
from src.web.app import create_app
from src.web.auth import encode_access_token


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    db_file = tmp_path / "test_course.db"
    return Settings(
        database_url=f"sqlite+aiosqlite:///{db_file}",
        jwt_secret="test-jwt-secret-key",
        jwt_issuer="course-service",
        jwt_audience="course-services",
        webhook_secret="test-webhook-secret",
        webhook_clock_skew_seconds=300,
        checker_base_url=None,
    )


@pytest.fixture
async def db_engine(settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(settings.database_url, echo=False)

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_fk(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
def session_factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(db_engine, expire_on_commit=False)


@pytest.fixture
def app(
    settings: Settings,
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> FastAPI:
    return create_app(
        settings,
        checker=NoopChecker(),
        session_factory=session_factory,
        engine=db_engine,
    )


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client


def make_auth_headers(
    settings: Settings,
    *,
    user_id: int,
    role: str,
    expires_in: int = 3600,
) -> dict[str, str]:
    token = encode_access_token(
        user_id=user_id,
        role=role,
        secret=settings.jwt_secret,
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
        expires_in=expires_in,
    )
    return {"Authorization": f"Bearer {token}"}


def sign_webhook_payload(
    secret: str, payload: dict[str, Any], *, timestamp: int | None = None
) -> tuple[bytes, dict[str, str]]:
    ts = str(int(time.time()) if timestamp is None else timestamp)
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    digest = hmac.new(secret.encode(), ts.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-Webhook-Timestamp": ts,
        "X-Webhook-Signature": f"sha256={digest}",
    }
    return raw_body, headers
