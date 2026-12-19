"""Small ports and DTOs used by application services and implemented by adapters."""

from __future__ import annotations

import builtins
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

if TYPE_CHECKING:
    from src.infrastructure.db.models import (
        Assignment,
        Course,
        Enrollment,
        IdempotencyRecord,
        OutboxEvent,
        Review,
        Submission,
        SubmissionStatus,
    )


@dataclass(frozen=True)
class CheckResult:
    """Anti-Corruption Layer DTO returned by an external plagiarism checker."""

    status: SubmissionStatus
    job_id: str | None = None
    result: dict[str, Any] | None = None


@dataclass(frozen=True)
class RateLimitResult:
    """Outcome of a single rate-limit check for an incoming request."""

    allowed: bool
    limit: int
    remaining: int
    retry_after: int


class CachePort(Protocol):
    async def get(self, key: str) -> str | None: ...
    async def set(self, key: str, value: str, *, ttl_seconds: int) -> None: ...
    async def delete(self, *keys: str) -> None: ...


class RateLimiterPort(Protocol):
    async def check(self, key: str, *, limit: int, window_seconds: int) -> RateLimitResult: ...


class CourseRepository(Protocol):
    async def get(self, course_id: UUID) -> Course | None: ...

    async def list(
        self,
        *,
        offset: int,
        limit: int,
        sort: str,
        professor_id: int | None = None,
        student_id: int | None = None,
        student_visible_only: bool = False,
    ) -> list[Course]: ...

    async def count(
        self,
        *,
        professor_id: int | None = None,
        student_id: int | None = None,
        student_visible_only: bool = False,
    ) -> int: ...

    async def add(self, course: Course) -> Course: ...
    async def delete(self, course: Course) -> None: ...
    async def enrollment_exists(self, course_id: UUID, student_id: int) -> bool: ...
    async def get_enrollment(self, course_id: UUID, student_id: int) -> Enrollment | None: ...
    async def enroll(self, course_id: UUID, student_id: int) -> Enrollment: ...
    async def unenroll(self, course_id: UUID, student_id: int) -> None: ...
    async def list_students(self, course_id: UUID) -> builtins.list[int]: ...


class AssignmentRepository(Protocol):
    async def get(self, assignment_id: UUID) -> Assignment | None: ...

    async def list_for_course(
        self, course_id: UUID, *, offset: int, limit: int, published_only: bool = False
    ) -> list[Assignment]: ...

    async def count_for_course(self, course_id: UUID, *, published_only: bool = False) -> int: ...
    async def add(self, assignment: Assignment) -> Assignment: ...
    async def delete(self, assignment: Assignment) -> None: ...


class SubmissionRepository(Protocol):
    async def get(self, submission_id: UUID) -> Submission | None: ...

    async def list_for_student(
        self, student_id: int, *, offset: int, limit: int
    ) -> list[Submission]: ...

    async def count_for_student(self, student_id: int) -> int: ...
    async def get_by_idempotency_key(self, student_id: int, key: str) -> Submission | None: ...

    async def latest_for_assignment(
        self, assignment_id: UUID, student_id: int
    ) -> Submission | None: ...

    async def add(self, submission: Submission) -> Submission: ...


class ReviewRepository(Protocol):
    async def get_for_submission(self, submission_id: UUID) -> Review | None: ...
    async def add(self, review: Review) -> Review: ...


class WebhookRepository(Protocol):
    async def exists(self, event_id: str) -> bool: ...
    async def add(self, event_id: str) -> None: ...
    async def delete_older_than(self, cutoff: datetime) -> int: ...


class IdempotencyRepository(Protocol):
    async def get(self, key: str) -> IdempotencyRecord | None: ...
    async def add(self, record: IdempotencyRecord) -> None: ...
    async def delete_older_than(self, cutoff: datetime) -> int: ...


class OutboxRepository(Protocol):
    async def add(self, event: OutboxEvent) -> OutboxEvent: ...
    async def list_pending(self, *, limit: int = 50) -> list[OutboxEvent]: ...
    async def mark_processed(self, event: OutboxEvent) -> None: ...
    async def mark_failed(self, event: OutboxEvent, error: str) -> None: ...


class UnitOfWork(Protocol):
    @property
    def courses(self) -> CourseRepository: ...
    @property
    def assignments(self) -> AssignmentRepository: ...
    @property
    def submissions(self) -> SubmissionRepository: ...
    @property
    def reviews(self) -> ReviewRepository: ...
    @property
    def idempotency(self) -> IdempotencyRepository: ...
    @property
    def webhooks(self) -> WebhookRepository: ...
    @property
    def outbox(self) -> OutboxRepository: ...

    async def __aenter__(self) -> UnitOfWork: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...
    async def rollback(self) -> None: ...


UnitOfWorkFactory = Callable[[], UnitOfWork]


class Checker(Protocol):
    async def check(
        self, *, submission_id: UUID, source_code: str, language: str
    ) -> CheckResult | None: ...


class SubmissionTaskDispatcher(Protocol):
    def enqueue_submission_check(
        self,
        *,
        submission_id: UUID,
        source_code: str,
        language: str,
        idempotency_key: str,
    ) -> None: ...


class OutboxPublisher(Protocol):
    async def publish(self, event: OutboxEvent) -> None: ...


class SessionFactory(Protocol):
    def __call__(self) -> AsyncIterator[Any]: ...
