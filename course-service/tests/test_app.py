"""Lab 1 & Lab 3 baseline tests: health check, OpenAPI, Swagger, and correlation IDs."""

from __future__ import annotations

import logging

import httpx2 as httpx
import pytest

from src.core.services import get_service_info
from src.web.request_context import RequestIdFilter, request_id_var

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_service_health(client: httpx.AsyncClient) -> None:
    response = await client.get("/service/")
    assert response.status_code == 200
    assert response.json() == {
        "healthy": True,
        "database": "ok",
        "checker": "not_configured",
        "cache": "memory",
    }
    assert "X-Request-ID" in response.headers


@pytest.mark.asyncio
async def test_root_returns_problem_detail_404(client: httpx.AsyncClient) -> None:
    response = await client.get("/", headers={"X-Request-ID": "req-custom-123"})
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.headers["X-Request-ID"] == "req-custom-123"
    body = response.json()
    assert body["status"] == 404
    assert body["path"] == "/"
    assert body["request_id"] == "req-custom-123"


@pytest.mark.asyncio
async def test_openapi_and_swagger(client: httpx.AsyncClient) -> None:
    openapi = await client.get("/openapi.json")
    assert openapi.status_code == 200
    assert openapi.json()["openapi"].startswith("3.1.")

    docs = await client.get("/docs")
    assert docs.status_code == 200
    assert "<!DOCTYPE html>" in docs.text


def test_request_id_filter_and_service_info_helper() -> None:
    assert get_service_info().healthy is True
    token = request_id_var.set("req-filter-check")
    try:
        record = logging.LogRecord("test", logging.INFO, __file__, 1, "msg", (), None)
        assert RequestIdFilter().filter(record) is True
        assert record.request_id == "req-filter-check"  # type: ignore[attr-defined]
    finally:
        request_id_var.reset(token)
