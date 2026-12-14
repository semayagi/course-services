"""Unit of Work keeps a request's repositories in one transaction."""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.infrastructure.db.repositories import (
    SqlAssignmentRepository,
    SqlCourseRepository,
    SqlReviewRepository,
    SqlSubmissionRepository,
    SqlWebhookRepository,
    SqlIdempotencyRepository,
)


class SqlAlchemyUnitOfWork:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self.session: AsyncSession | None = None

    async def __aenter__(self) -> "SqlAlchemyUnitOfWork":
        self.session = self._session_factory()
        self.courses = SqlCourseRepository(self.session)
        self.assignments = SqlAssignmentRepository(self.session)
        self.submissions = SqlSubmissionRepository(self.session)
        self.reviews = SqlReviewRepository(self.session)
        self.webhooks = SqlWebhookRepository(self.session)
        self.idempotency = SqlIdempotencyRepository(self.session)
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        if self.session is None:
            return
        if exc_type is not None:
            await self.session.rollback()
        await self.session.close()

    async def commit(self) -> None:
        if self.session is None:
            raise RuntimeError("Unit of Work has not been entered")
        await self.session.commit()

    async def rollback(self) -> None:
        if self.session is None:
            raise RuntimeError("Unit of Work has not been entered")
        await self.session.rollback()
