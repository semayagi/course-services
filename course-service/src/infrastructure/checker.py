"""HTTP adapter for the external plagiarism checker (timeouts, retry, breaker)."""

import asyncio
import time
from uuid import UUID

import httpx2 as httpx

from src.core.config import Settings
from src.domain.errors import ExternalServiceError


class CircuitOpenError(ExternalServiceError):
    code = "CHECKER_CIRCUIT_OPEN"


class NoopChecker:
    """Keeps local course workflows usable when no checker URL is configured."""

    async def check(self, *, submission_id: UUID, source_code: str, language: str) -> None:
        return None


class HttpPlagiarismChecker:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        if not settings.checker_base_url:
            raise ValueError("checker_base_url is required for the HTTP checker")
        self.settings = settings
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

    async def check(self, *, submission_id: UUID, source_code: str, language: str) -> dict:
        await self._enter_circuit()
        try:
            async with self._bulkhead:
                result = await self._request_with_retry(submission_id, source_code, language)
        except Exception:
            await self._record_failure()
            raise
        await self._record_success()
        return result

    async def _request_with_retry(self, submission_id: UUID, source_code: str, language: str) -> dict:
        for attempt in range(self.settings.checker_max_attempts):
            try:
                response = await self.client.post(
                    "/checks",
                    json={
                        "submission_id": str(submission_id),
                        "source_code": source_code,
                        "language": language,
                    },
                    headers={"Idempotency-Key": str(submission_id)},
                )
                if response.status_code == 429 or response.status_code >= 500:
                    response.raise_for_status()
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                if status < 500 and status != 429:
                    raise ExternalServiceError(f"Checker rejected submission with HTTP {status}") from error
                if attempt + 1 == self.settings.checker_max_attempts:
                    raise ExternalServiceError("Checker remained unavailable after retries") from error
            except (httpx.TimeoutException, httpx.NetworkError) as error:
                if attempt + 1 == self.settings.checker_max_attempts:
                    raise ExternalServiceError("Checker request timed out or failed") from error
            await asyncio.sleep(min(0.1 * (2**attempt), 0.5))
        raise ExternalServiceError("Checker request failed")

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
            if self._opened_at is not None or self._failures >= self.settings.checker_failure_threshold:
                self._opened_at = time.monotonic()

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()
