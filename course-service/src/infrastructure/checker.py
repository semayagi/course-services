"""HTTP Anti-Corruption Layer adapter for the external plagiarism checker.

Implements Timeout, Retry (exponential backoff), Circuit Breaker, and Bulkhead.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from uuid import UUID

import httpx2 as httpx

from src.core.config import Settings
from src.domain.errors import ExternalServiceError
from src.domain.ports import CheckResult
from src.infrastructure.db.models import SubmissionStatus


class CircuitOpenError(ExternalServiceError):
    code = "CHECKER_CIRCUIT_OPEN"


class NoopChecker:
    """Keeps local course workflows usable when no checker URL is configured."""

    async def check(
        self, *, submission_id: UUID, source_code: str, language: str
    ) -> CheckResult | None:
        return None


class HttpPlagiarismChecker:
    """Resilient HTTP client + Anti-Corruption Layer for plagiarism-service."""

    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient | None = None,
        *,
        endpoint: str = "/checks",
        backoff_base_seconds: float = 0.05,
    ) -> None:
        if not settings.checker_base_url:
            raise ValueError("checker_base_url is required for the HTTP checker")
        self.settings = settings
        self.endpoint = endpoint
        self.backoff_base_seconds = backoff_base_seconds
        self.client = client or httpx.AsyncClient(
            base_url=settings.checker_base_url.rstrip("/"),
            timeout=httpx.Timeout(settings.checker_timeout_seconds),
            limits=httpx.Limits(max_connections=settings.checker_max_concurrency),
        )
        self._owns_client = client is None
        self._bulkhead = asyncio.Semaphore(settings.checker_max_concurrency)
        self._lock = asyncio.Lock()
        self._failures = 0
        self._opened_at: float | None = None
        self._half_open_in_flight = False

    async def check(self, *, submission_id: UUID, source_code: str, language: str) -> CheckResult:
        await self._enter_circuit()
        try:
            async with self._bulkhead:
                raw = await self._request_with_retry(submission_id, source_code, language)
        except Exception:
            await self._record_failure()
            raise
        await self._record_success()
        return self._translate_response(raw)

    async def probe(self, path: str = "/", params: dict[str, Any] | None = None) -> httpx.Response:
        """Execute a resilient GET request (used for health probes and chaos tests)."""
        await self._enter_circuit()
        try:
            async with self._bulkhead:
                response = await self._get_with_retry(path, params=params)
        except Exception:
            await self._record_failure()
            raise
        await self._record_success()
        return response

    async def _get_with_retry(
        self, path: str, params: dict[str, Any] | None = None
    ) -> httpx.Response:
        for attempt in range(self.settings.checker_max_attempts):
            try:
                response = await asyncio.wait_for(
                    self.client.get(path, params=params),
                    timeout=self.settings.checker_timeout_seconds,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    response.raise_for_status()
                response.raise_for_status()
                return response
            except httpx.HTTPStatusError as error:
                status_code = error.response.status_code
                if status_code < 500 and status_code != 429:
                    raise ExternalServiceError(
                        f"External service rejected request with HTTP {status_code}"
                    ) from error
                if attempt + 1 == self.settings.checker_max_attempts:
                    raise ExternalServiceError(
                        "External service remained unavailable after retries"
                    ) from error
            except (httpx.RequestError, httpx.StreamError, TimeoutError, ConnectionError) as error:
                if attempt + 1 == self.settings.checker_max_attempts:
                    raise ExternalServiceError(
                        "External service request timed out or failed"
                    ) from error
            await asyncio.sleep(min(self.backoff_base_seconds * (2**attempt), 0.5))
        raise ExternalServiceError("External service request failed")

    async def _request_with_retry(
        self, submission_id: UUID, source_code: str, language: str
    ) -> dict[str, Any]:
        for attempt in range(self.settings.checker_max_attempts):
            try:
                response = await asyncio.wait_for(
                    self.client.post(
                        self.endpoint,
                        json={
                            "submission_id": str(submission_id),
                            "source_code": source_code,
                            "language": language,
                        },
                        headers={"Idempotency-Key": str(submission_id)},
                    ),
                    timeout=self.settings.checker_timeout_seconds,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    response.raise_for_status()
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ExternalServiceError("Checker returned a non-object JSON payload")
                return payload
            except httpx.HTTPStatusError as error:
                status_code = error.response.status_code
                if status_code < 500 and status_code != 429:
                    raise ExternalServiceError(
                        f"Checker rejected submission with HTTP {status_code}"
                    ) from error
                if attempt + 1 == self.settings.checker_max_attempts:
                    raise ExternalServiceError(
                        "Checker remained unavailable after retries"
                    ) from error
            except (
                httpx.RequestError,
                httpx.StreamError,
                TimeoutError,
                ConnectionError,
                ValueError,
            ) as error:
                if attempt + 1 == self.settings.checker_max_attempts:
                    raise ExternalServiceError("Checker request timed out or failed") from error
            await asyncio.sleep(min(self.backoff_base_seconds * (2**attempt), 0.5))
        raise ExternalServiceError("Checker request failed")

    @staticmethod
    def _translate_response(raw: dict[str, Any]) -> CheckResult:
        """ACL translation from external checker contract into internal domain DTO."""
        raw_status = str(raw.get("status", SubmissionStatus.PROCESSING)).upper()
        try:
            mapped_status = SubmissionStatus(raw_status)
        except ValueError:
            mapped_status = SubmissionStatus.PROCESSING
        raw_job_id = raw.get("job_id")
        job_id = str(raw_job_id) if raw_job_id is not None else None
        raw_result = raw.get("result")
        result = raw_result if isinstance(raw_result, dict) else None
        return CheckResult(status=mapped_status, job_id=job_id, result=result)

    async def _enter_circuit(self) -> None:
        async with self._lock:
            if self._opened_at is None:
                return
            elapsed = time.monotonic() - self._opened_at
            if elapsed < self.settings.checker_recovery_seconds:
                raise CircuitOpenError("Checker circuit is open")
            if self._half_open_in_flight:
                raise CircuitOpenError("Checker recovery probe is already in progress")
            self._half_open_in_flight = True

    async def _record_success(self) -> None:
        async with self._lock:
            self._failures = 0
            self._opened_at = None
            self._half_open_in_flight = False

    async def _record_failure(self) -> None:
        async with self._lock:
            self._failures += 1
            self._half_open_in_flight = False
            if (
                self._opened_at is not None
                or self._failures >= self.settings.checker_failure_threshold
            ):
                self._opened_at = time.monotonic()

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()
