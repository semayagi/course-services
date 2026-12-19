"""SQLAlchemy implementations of the domain repository ports."""

from __future__ import annotations

import builtins
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.infrastructure.db.models import (
    Assignment,
    AssignmentStatus,
    Course,
    CourseStatus,
    Enrollment,
    IdempotencyRecord,
    OutboxEvent,
    OutboxStatus,
    ProcessedWebhook,
    Review,
    Submission,
    utc_now,
)

STUDENT_VISIBLE_COURSE_STATUSES = (CourseStatus.PUBLISHED, CourseStatus.COMPLETED)


class SqlCourseRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, course_id: UUID) -> Course | None:
        statement = (
            select(Course).where(Course.id == course_id).options(selectinload(Course.enrollments))
        )
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def list(
        self,
        *,
        offset: int,
        limit: int,
        sort: str,
        professor_id: int | None = None,
        student_id: int | None = None,
        student_visible_only: bool = False,
    ) -> list[Course]:
        statement = select(Course)
        if professor_id is not None:
            statement = statement.where(Course.professor_id == professor_id)
        if student_id is not None:
            statement = statement.join(Enrollment).where(Enrollment.student_id == student_id)
        if student_visible_only:
            statement = statement.where(Course.status.in_(STUDENT_VISIBLE_COURSE_STATUSES))
        sort_parts = sort.split(":", maxsplit=1)
        sort_column = getattr(Course, sort_parts[0])
        is_desc = len(sort_parts) == 2 and sort_parts[1] == "desc"
        statement = statement.order_by(sort_column.desc() if is_desc else sort_column.asc())
        statement = statement.offset(offset).limit(limit)
        return list((await self.session.scalars(statement)).unique().all())

    async def count(
        self,
        *,
        professor_id: int | None = None,
        student_id: int | None = None,
        student_visible_only: bool = False,
    ) -> int:
        statement = select(func.count(Course.id)).select_from(Course)
        if professor_id is not None:
            statement = statement.where(Course.professor_id == professor_id)
        if student_id is not None:
            statement = statement.join(Enrollment).where(Enrollment.student_id == student_id)
        if student_visible_only:
            statement = statement.where(Course.status.in_(STUDENT_VISIBLE_COURSE_STATUSES))
        return int(await self.session.scalar(statement) or 0)

    async def add(self, course: Course) -> Course:
        self.session.add(course)
        await self.session.flush()
        return course

    async def delete(self, course: Course) -> None:
        await self.session.delete(course)
        await self.session.flush()

    async def enrollment_exists(self, course_id: UUID, student_id: int) -> bool:
        value = await self.session.scalar(
            select(Enrollment.course_id).where(
                Enrollment.course_id == course_id, Enrollment.student_id == student_id
            )
        )
        return value is not None

    async def get_enrollment(self, course_id: UUID, student_id: int) -> Enrollment | None:
        statement = select(Enrollment).where(
            Enrollment.course_id == course_id, Enrollment.student_id == student_id
        )
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def enroll(self, course_id: UUID, student_id: int) -> Enrollment:
        enrollment = Enrollment(course_id=course_id, student_id=student_id)
        self.session.add(enrollment)
        await self.session.flush()
        return enrollment

    async def unenroll(self, course_id: UUID, student_id: int) -> None:
        await self.session.execute(
            delete(Enrollment).where(
                Enrollment.course_id == course_id, Enrollment.student_id == student_id
            )
        )

    async def list_students(self, course_id: UUID) -> builtins.list[int]:
        result = await self.session.scalars(
            select(Enrollment.student_id)
            .where(Enrollment.course_id == course_id)
            .order_by(Enrollment.student_id.asc())
        )
        return list(result.all())


class SqlAssignmentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, assignment_id: UUID) -> Assignment | None:
        statement = (
            select(Assignment)
            .where(Assignment.id == assignment_id)
            .options(selectinload(Assignment.course))
        )
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def list_for_course(
        self, course_id: UUID, *, offset: int, limit: int, published_only: bool = False
    ) -> list[Assignment]:
        statement = select(Assignment).where(Assignment.course_id == course_id)
        if published_only:
            statement = statement.where(Assignment.status == AssignmentStatus.PUBLISHED)
        statement = statement.order_by(Assignment.created_at.desc()).offset(offset).limit(limit)
        return list((await self.session.scalars(statement)).all())

    async def count_for_course(self, course_id: UUID, *, published_only: bool = False) -> int:
        statement = select(func.count(Assignment.id)).where(Assignment.course_id == course_id)
        if published_only:
            statement = statement.where(Assignment.status == AssignmentStatus.PUBLISHED)
        return int(await self.session.scalar(statement) or 0)

    async def add(self, assignment: Assignment) -> Assignment:
        self.session.add(assignment)
        await self.session.flush()
        return assignment

    async def delete(self, assignment: Assignment) -> None:
        await self.session.delete(assignment)
        await self.session.flush()


class SqlSubmissionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, submission_id: UUID) -> Submission | None:
        statement = (
            select(Submission)
            .where(Submission.id == submission_id)
            .options(
                selectinload(Submission.review),
                selectinload(Submission.assignment).selectinload(Assignment.course),
            )
        )
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def list_for_student(
        self, student_id: int, *, offset: int, limit: int
    ) -> list[Submission]:
        statement = (
            select(Submission)
            .where(Submission.student_id == student_id)
            .options(
                selectinload(Submission.review),
                selectinload(Submission.assignment).selectinload(Assignment.course),
            )
            .order_by(Submission.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
        return list((await self.session.scalars(statement)).all())

    async def count_for_student(self, student_id: int) -> int:
        statement = select(func.count(Submission.id)).where(Submission.student_id == student_id)
        return int(await self.session.scalar(statement) or 0)

    async def get_by_idempotency_key(self, student_id: int, key: str) -> Submission | None:
        statement = (
            select(Submission)
            .where(Submission.student_id == student_id, Submission.idempotency_key == key)
            .options(selectinload(Submission.review))
        )
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def latest_for_assignment(
        self, assignment_id: UUID, student_id: int
    ) -> Submission | None:
        statement = (
            select(Submission)
            .where(Submission.assignment_id == assignment_id, Submission.student_id == student_id)
            .order_by(Submission.attempt_number.desc())
            .limit(1)
        )
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def add(self, submission: Submission) -> Submission:
        self.session.add(submission)
        await self.session.flush()
        return submission


class SqlReviewRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_for_submission(self, submission_id: UUID) -> Review | None:
        statement = select(Review).where(Review.submission_id == submission_id)
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def add(self, review: Review) -> Review:
        self.session.add(review)
        await self.session.flush()
        return review


class SqlWebhookRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def exists(self, event_id: str) -> bool:
        value = await self.session.scalar(
            select(ProcessedWebhook.event_id).where(ProcessedWebhook.event_id == event_id)
        )
        return value is not None

    async def add(self, event_id: str) -> None:
        self.session.add(ProcessedWebhook(event_id=event_id))
        await self.session.flush()

    async def delete_older_than(self, cutoff: datetime) -> int:
        result = await self.session.execute(
            delete(ProcessedWebhook).where(ProcessedWebhook.processed_at < cutoff)
        )
        return int(getattr(result, "rowcount", 0) or 0)


class SqlIdempotencyRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, key: str) -> IdempotencyRecord | None:
        return await self.session.get(IdempotencyRecord, key)

    async def add(self, record: IdempotencyRecord) -> None:
        self.session.add(record)
        await self.session.flush()

    async def delete_older_than(self, cutoff: datetime) -> int:
        result = await self.session.execute(
            delete(IdempotencyRecord).where(IdempotencyRecord.created_at < cutoff)
        )
        return int(getattr(result, "rowcount", 0) or 0)


class SqlOutboxRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, event: OutboxEvent) -> OutboxEvent:
        self.session.add(event)
        await self.session.flush()
        return event

    async def list_pending(self, *, limit: int = 50) -> list[OutboxEvent]:
        statement = (
            select(OutboxEvent)
            .where(OutboxEvent.status == OutboxStatus.PENDING)
            .order_by(OutboxEvent.created_at.asc())
            .limit(limit)
        )
        return list((await self.session.scalars(statement)).all())

    async def mark_processed(self, event: OutboxEvent) -> None:
        event.status = OutboxStatus.PROCESSED
        event.processed_at = utc_now()
        event.attempts += 1
        event.last_error = None
        await self.session.flush()

    async def mark_failed(self, event: OutboxEvent, error: str) -> None:
        event.status = OutboxStatus.FAILED
        event.attempts += 1
        event.last_error = error[:512]
        await self.session.flush()
