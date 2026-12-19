"""Labs 4 & 5 tests: isolated use cases, Transactional Outbox, optimistic lock, and N+1 check."""

from __future__ import annotations

from types import TracebackType
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.application.course_service import CourseService
from src.application.outbox_relay import OutboxRelay
from src.domain.errors import ConflictError
from src.infrastructure.db.models import (
    Assignment,
    AssignmentStatus,
    Course,
    CourseStatus,
    IdempotencyRecord,
    OutboxEvent,
    OutboxStatus,
    Review,
    Submission,
    SubmissionStatus,
)
from src.infrastructure.db.uow import SqlAlchemyUnitOfWork
from src.web.auth import Actor
from src.web.schemas import CourseCreate

pytestmark = pytest.mark.unit

COURSE_DESC = (
    "Курс по архитектуре backend-приложений, паттернам проектирования, ORM и миграциям баз данных."
)


class _InMemoryCourseRepo:
    def __init__(self, store: dict[UUID, Course]) -> None:
        self.store = store

    async def get(self, course_id: UUID) -> Course | None:
        return self.store.get(course_id)

    async def add(self, course: Course) -> Course:
        if course.id is None:
            course.id = uuid4()
        self.store[course.id] = course
        return course


class _InMemoryIdempotencyRepo:
    def __init__(self, store: dict[str, IdempotencyRecord]) -> None:
        self.store = store

    async def get(self, key: str) -> IdempotencyRecord | None:
        return self.store.get(key)

    async def add(self, record: IdempotencyRecord) -> None:
        self.store[record.key] = record


class _InMemoryOutboxRepo:
    def __init__(self, events: list[OutboxEvent]) -> None:
        self.events = events

    async def add(self, event_item: OutboxEvent) -> OutboxEvent:
        self.events.append(event_item)
        return event_item


class _InMemoryUoW:
    def __init__(
        self,
        courses: dict[UUID, Course],
        idempotency: dict[str, IdempotencyRecord],
        outbox: list[OutboxEvent],
    ) -> None:
        self.courses: Any = _InMemoryCourseRepo(courses)
        self.assignments: Any = None
        self.submissions: Any = None
        self.reviews: Any = None
        self.webhooks: Any = None
        self.idempotency: Any = _InMemoryIdempotencyRepo(idempotency)
        self.outbox: Any = _InMemoryOutboxRepo(outbox)
        self.committed = False

    async def __aenter__(self) -> _InMemoryUoW:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.committed = False


@pytest.mark.asyncio
async def test_course_service_isolated_without_database() -> None:
    """Lab 4: verify business logic is testable with in-memory ports and writes outbox."""
    courses: dict[UUID, Course] = {}
    idem: dict[str, IdempotencyRecord] = {}
    outbox: list[OutboxEvent] = []

    service = CourseService(lambda: _InMemoryUoW(courses, idem, outbox))
    admin = Actor(user_id=0, role="admin")
    payload = CourseCreate(
        title="Чистая архитектура в Python",
        description=COURSE_DESC,
        professor_id=1,
        status=CourseStatus.PUBLISHED,
    )

    course, created = await service.create_course(admin, payload, str(uuid4()))
    assert created is True
    assert course.id in courses
    assert len(outbox) == 1
    assert outbox[0].event_type == "course.created"


@pytest.mark.asyncio
async def test_transactional_outbox_relay_processed_and_failed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Lab 4: OutboxRelay dispatches pending events and records PROCESSED/FAILED states."""
    uow_factory = lambda: SqlAlchemyUnitOfWork(session_factory)  # noqa: E731
    service = CourseService(uow_factory)
    admin = Actor(user_id=0, role="admin")
    await service.create_course(
        admin,
        CourseCreate(
            title="Асинхронный Python и Outbox",
            description=COURSE_DESC,
            professor_id=1,
            status=CourseStatus.PUBLISHED,
        ),
        str(uuid4()),
    )

    published: list[str] = []

    class _FakePublisher:
        async def publish(self, event_item: OutboxEvent) -> None:
            published.append(event_item.event_type)

    relay = OutboxRelay(uow_factory, _FakePublisher())
    count = await relay.relay_once()
    assert count == 1
    assert published == ["course.created"]

    async with uow_factory() as uow:
        assert await uow.outbox.list_pending() == []

    # Verify failure path marks event FAILED without crashing relay
    async with uow_factory() as uow:
        failing_event = await uow.outbox.add(
            OutboxEvent(
                aggregate_type="course",
                aggregate_id="test",
                event_type="course.fail",
                payload={},
            )
        )
        failing_id = failing_event.id
        await uow.commit()

    class _BrokenPublisher:
        async def publish(self, event_item: OutboxEvent) -> None:
            raise RuntimeError("broker unreachable")

    failed_count = await OutboxRelay(uow_factory, _BrokenPublisher()).relay_once()
    assert failed_count == 0
    async with session_factory() as session:
        stored = await session.get(OutboxEvent, failing_id)
        assert stored is not None
        assert stored.status == OutboxStatus.FAILED
        assert stored.last_error == "broker unreachable"


@pytest.mark.asyncio
async def test_optimistic_lock_translates_stale_data_to_conflict_error(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Lab 5: StaleDataError is converted into domain ConflictError (HTTP 409)."""
    uow_factory = lambda: SqlAlchemyUnitOfWork(session_factory)  # noqa: E731
    async with uow_factory() as uow:
        course = await uow.courses.add(
            Course(
                title="Оптимистичная блокировка ORM",
                description=COURSE_DESC,
                professor_id=1,
                status=CourseStatus.DRAFT,
            )
        )
        course_id = course.id
        await uow.commit()

    async with uow_factory() as uow1, uow_factory() as uow2:
        c1 = await uow1.courses.get(course_id)
        c2 = await uow2.courses.get(course_id)
        assert c1 is not None and c2 is not None

        c1.title = "Первое конкурентное обновление"
        await uow1.commit()

        c2.title = "Второе устаревшее обновление"
        with pytest.raises(ConflictError) as exc_info:
            await uow2.commit()
        assert exc_info.value.code == "CONCURRENT_MODIFICATION"
        assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_list_submissions_prevents_n_plus_one_queries(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Lab 5: verify selectinload eliminates N+1 when reading submissions with reviews."""
    uow_factory = lambda: SqlAlchemyUnitOfWork(session_factory)  # noqa: E731
    async with uow_factory() as uow:
        course = await uow.courses.add(
            Course(
                title="Оптимизация SQLAlchemy N+1",
                description=COURSE_DESC,
                professor_id=1,
                status=CourseStatus.PUBLISHED,
            )
        )
        assignment = await uow.assignments.add(
            Assignment(
                course_id=course.id,
                title="Задание по ORM",
                description="Продемонстрируйте устранение проблемы N+1 запросов.",
                status=AssignmentStatus.PUBLISHED,
                max_attempts=10,
            )
        )
        for attempt in range(1, 6):
            sub = await uow.submissions.add(
                Submission(
                    assignment_id=assignment.id,
                    student_id=42,
                    attempt_number=attempt,
                    idempotency_key=str(uuid4()),
                    language="python",
                    source_code=f"x = {attempt}",
                    status=SubmissionStatus.COMPLETED,
                )
            )
            await uow.reviews.add(
                Review(
                    submission_id=sub.id,
                    reviewer_id=1,
                    score=80.0 + attempt,
                    feedback="OK",
                )
            )
        await uow.commit()

    executed_sql: list[str] = []

    def _count_queries(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _context: Any, _executemany: Any
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            executed_sql.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _count_queries)
    try:
        async with uow_factory() as uow:
            submissions = await uow.submissions.list_for_student(42, offset=0, limit=10)
            assert len(submissions) == 5
            # Accessing related review, assignment, and course must NOT trigger lazy queries
            scores = [s.review.score for s in submissions if s.review is not None]
            titles = [s.assignment.course.title for s in submissions]
            assert len(scores) == 5
            assert len(titles) == 5
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _count_queries)

    # 1 query for submissions + 3 selectinload queries (review, assignment, course) = 4
    # Without selectinload, 5 submissions would trigger 1 + 5*3 = 16 SELECT queries.
    assert len(executed_sql) <= 4
