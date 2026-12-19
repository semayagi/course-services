"""Lab 6 tests: resilient HTTP client (Timeout, Retry, Breaker, Bulkhead) and HMAC webhooks."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from uuid import uuid4

import httpx2 as httpx
import pytest
from fastapi import FastAPI, Query, Response
from fastapi.responses import StreamingResponse

from src.core.config import Settings
from src.domain.errors import ExternalServiceError
from src.infrastructure.checker import CircuitOpenError, HttpPlagiarismChecker
from src.infrastructure.db.models import SubmissionStatus
from tests.conftest import make_auth_headers, sign_webhook_payload

pytestmark = pytest.mark.unit


def build_unstable_external_app() -> FastAPI:
    """Mock unstable external service from Lab 6 specification."""
    ext_app = FastAPI()

    async def unstable_stream(delay: float) -> AsyncIterator[bytes]:
        yield b"1" * 100
        await asyncio.sleep(delay)
        raise ConnectionResetError("simulated broken stream")

    @ext_app.get("/")
    async def chaos_endpoint(
        status_code: int = Query(default=200),
        delay: float = Query(default=0.0),
        broken_content: bool = Query(default=False),
        broken_stream: bool = Query(default=False),
    ) -> Response:
        if delay:
            await asyncio.sleep(delay)
        if broken_content:
            return Response(status_code=status_code, content=b"", headers={"Content-Length": "10"})
        if broken_stream:
            return StreamingResponse(unstable_stream(delay))
        return Response(status_code=status_code, content=b"ok")

    return ext_app


@pytest.mark.asyncio
async def test_checker_acl_translation_and_retry_recovery() -> None:
    attempts = 0
    seen_idempotency_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        seen_idempotency_keys.append(request.headers["Idempotency-Key"])
        if attempts < 3:
            return httpx.Response(503, json={"detail": "temporary overload"})
        return httpx.Response(
            200,
            json={"job_id": "job-42", "status": "PROCESSING", "result": {"similarity": 0.05}},
        )

    settings = Settings(
        checker_base_url="http://plagiarism.local",
        checker_max_attempts=3,
        checker_timeout_seconds=1.0,
    )
    async with httpx.AsyncClient(
        base_url="http://plagiarism.local", transport=httpx.MockTransport(handler)
    ) as http_client:
        checker = HttpPlagiarismChecker(settings, client=http_client, backoff_base_seconds=0.001)
        sub_id = uuid4()
        result = await checker.check(
            submission_id=sub_id, source_code="print(1)", language="python"
        )

    assert attempts == 3
    assert seen_idempotency_keys == [str(sub_id)] * 3
    assert result.job_id == "job-42"
    assert result.status == SubmissionStatus.PROCESSING
    assert result.result == {"similarity": 0.05}


@pytest.mark.asyncio
async def test_checker_handles_lab6_chaos_scenarios() -> None:
    ext_app = build_unstable_external_app()
    settings = Settings(
        checker_base_url="http://chaos.local",
        checker_max_attempts=2,
        checker_timeout_seconds=0.1,
        checker_failure_threshold=10,
    )
    transport = httpx.ASGITransport(app=ext_app)
    async with httpx.AsyncClient(
        base_url="http://chaos.local", transport=transport, timeout=httpx.Timeout(0.1)
    ) as http_client:
        checker = HttpPlagiarismChecker(settings, client=http_client, backoff_base_seconds=0.001)

        # 1. Healthy response
        ok = await checker.probe("/", params={"status_code": 200})
        assert ok.status_code == 200

        # 2. HTTP 500 exhausts retries -> ExternalServiceError
        with pytest.raises(ExternalServiceError):
            await checker.probe("/", params={"status_code": 500})

        # 3. Delay exceeding timeout -> ExternalServiceError
        with pytest.raises(ExternalServiceError):
            await checker.probe("/", params={"delay": 0.3})

        # 4. Broken stream -> ExternalServiceError
        with pytest.raises(ExternalServiceError):
            await checker.probe("/", params={"broken_stream": True, "delay": 0.01})


@pytest.mark.asyncio
async def test_checker_circuit_breaker_and_bulkhead() -> None:
    should_fail = True
    in_flight = 0
    max_in_flight = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.02)
            if should_fail:
                return httpx.Response(500)
            return httpx.Response(200, json={"job_id": "ok", "status": "COMPLETED"})
        finally:
            in_flight -= 1

    settings = Settings(
        checker_base_url="http://breaker.local",
        checker_max_attempts=1,
        checker_failure_threshold=2,
        checker_recovery_seconds=0.05,
        checker_max_concurrency=2,
    )
    async with httpx.AsyncClient(
        base_url="http://breaker.local", transport=httpx.MockTransport(handler)
    ) as http_client:
        checker = HttpPlagiarismChecker(settings, client=http_client, backoff_base_seconds=0.001)

        # Trip circuit breaker after 2 failures
        for _ in range(2):
            with pytest.raises(ExternalServiceError):
                await checker.check(submission_id=uuid4(), source_code="x", language="python")

        # Circuit is now OPEN -> fast fail without calling transport
        with pytest.raises(CircuitOpenError):
            await checker.check(submission_id=uuid4(), source_code="x", language="python")

        # Wait for recovery window -> HALF-OPEN probe succeeds -> CLOSED
        should_fail = False
        await asyncio.sleep(0.06)
        recovered = await checker.check(submission_id=uuid4(), source_code="x", language="python")
        assert recovered.status == SubmissionStatus.COMPLETED

        # Bulkhead caps concurrency to checker_max_concurrency=2
        max_in_flight = 0
        await asyncio.gather(
            *[
                checker.check(submission_id=uuid4(), source_code="x", language="python")
                for _ in range(6)
            ]
        )
        assert max_in_flight <= 2


@pytest.mark.asyncio
async def test_signed_plagiarism_webhook_security_and_deduplication(
    client: httpx.AsyncClient, settings: Settings
) -> None:
    admin = make_auth_headers(settings, user_id=0, role="admin")
    teacher = make_auth_headers(settings, user_id=1, role="teacher")
    student = make_auth_headers(settings, user_id=10, role="student")

    course = (
        await client.post(
            "/api/v1/courses",
            headers={**admin, "Idempotency-Key": str(uuid4())},
            json={
                "title": "Интеграции и надежные вебхуки",
                "description": (
                    "Практический курс по отказоустойчивым интеграциям, HMAC-подписям и защите "
                    "вебхуков от повторов и подмен."
                ),
                "professor_id": 1,
                "status": "PUBLISHED",
            },
        )
    ).json()
    await client.post(
        f"/api/v1/courses/{course['id']}/students/10",
        headers={**admin, "Idempotency-Key": str(uuid4())},
    )
    assignment = (
        await client.post(
            f"/api/v1/courses/{course['id']}/assignments",
            headers={**teacher, "Idempotency-Key": str(uuid4())},
            json={
                "title": "Лаба 6: Вебхуки",
                "description": "Проверьте подпись HMAC-SHA256 и дедупликацию event_id.",
                "status": "PUBLISHED",
                "max_attempts": 3,
            },
        )
    ).json()
    submission = (
        await client.post(
            "/api/v1/submissions",
            headers={**student, "Idempotency-Key": str(uuid4())},
            json={
                "assignment_id": assignment["id"],
                "language": "python",
                "source_code": "print('hello')",
            },
        )
    ).json()

    event_payload = {
        "event_id": "evt-plag-001",
        "submission_id": submission["id"],
        "status": "COMPLETED",
        "job_id": "job-999",
        "result": {"similarity": 0.12, "passed": True},
    }

    # 1. Invalid signature -> 401
    raw_body, headers = sign_webhook_payload("wrong-secret", event_payload)
    bad_sig = await client.post("/api/v1/webhooks/plagiarism", content=raw_body, headers=headers)
    assert bad_sig.status_code == 401
    assert bad_sig.json()["code"] == "WEBHOOK_INVALID"

    # 2. Stale timestamp -> 401 WEBHOOK_EXPIRED
    raw_body, stale_headers = sign_webhook_payload(
        settings.webhook_secret, event_payload, timestamp=int(time.time()) - 600
    )
    stale = await client.post(
        "/api/v1/webhooks/plagiarism", content=raw_body, headers=stale_headers
    )
    assert stale.status_code == 401
    assert stale.json()["code"] == "WEBHOOK_EXPIRED"

    # 3. Valid webhook -> 202 and updates submission
    raw_body, valid_headers = sign_webhook_payload(settings.webhook_secret, event_payload)
    accepted = await client.post(
        "/api/v1/webhooks/plagiarism", content=raw_body, headers=valid_headers
    )
    assert accepted.status_code == 202
    assert accepted.json() == {"accepted": True, "duplicate": False}

    updated_sub = (
        await client.get(f"/api/v1/submissions/{submission['id']}", headers=student)
    ).json()
    assert updated_sub["status"] == "COMPLETED"
    assert updated_sub["checker_job_id"] == "job-999"
    assert updated_sub["checker_result"] == {"similarity": 0.12, "passed": True}

    # 4. Duplicate event_id -> 202 with duplicate=True
    duplicate = await client.post(
        "/api/v1/webhooks/plagiarism", content=raw_body, headers=valid_headers
    )
    assert duplicate.status_code == 202
    assert duplicate.json() == {"accepted": True, "duplicate": True}
