"""Unit of Work keeps a request's repositories in one transaction."""

from __future__ import annotations

from types import TracebackType

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from src.domain.errors import ConflictError
from src.infrastructure.db.repositories import (
    SqlAssignmentRepository,
    SqlCourseRepository,
    SqlIdempotencyRepository,
    SqlOutboxRepository,
    SqlReviewRepository,
    SqlSubmissionRepository,
    SqlWebhookRepository,
)


class SqlAlchemyUnitOfWork:
    courses: SqlCourseRepository
    assignments: SqlAssignmentRepository
    submissions: SqlSubmissionRepository
    reviews: SqlReviewRepository
    webhooks: SqlWebhookRepository
    idempotency: SqlIdempotencyRepository
    outbox: SqlOutboxRepository

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self.session: AsyncSession | None = None

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        self.session = self._session_factory()
        self.courses = SqlCourseRepository(self.session)
        self.assignments = SqlAssignmentRepository(self.session)
        self.submissions = SqlSubmissionRepository(self.session)
        self.reviews = SqlReviewRepository(self.session)
        self.webhooks = SqlWebhookRepository(self.session)
        self.idempotency = SqlIdempotencyRepository(self.session)
        self.outbox = SqlOutboxRepository(self.session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self.session is None:
            return
        if exc_type is not None:
            await self.session.rollback()
        await self.session.close()

    async def commit(self) -> None:
        if self.session is None:
            raise RuntimeError("Unit of Work has not been entered")
        try:
            await self.session.commit()
        except StaleDataError as error:
            await self.session.rollback()
            raise ConflictError(
                "Resource was modified concurrently", code="CONCURRENT_MODIFICATION"
            ) from error

    async def rollback(self) -> None:
        if self.session is None:
            raise RuntimeError("Unit of Work has not been entered")
        await self.session.rollback()
