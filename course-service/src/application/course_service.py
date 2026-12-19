"""Course, enrollment, and assignment application use cases."""

from __future__ import annotations

import json
from uuid import UUID

from src.application.idempotency import fingerprint, make_record, validate_replay
from src.domain.errors import ConflictError, ForbiddenError, NotFoundError
from src.domain.ports import CachePort, UnitOfWork, UnitOfWorkFactory
from src.infrastructure.cache import NoopCacheAdapter
from src.infrastructure.db.models import (
    Assignment,
    Course,
    CourseStatus,
    Enrollment,
    OutboxEvent,
)
from src.web.auth import Actor
from src.web.schemas import (
    AssignmentCreate,
    AssignmentUpdate,
    CourseCreate,
    CourseRead,
    CourseUpdate,
)


def _course_cache_key(course_id: UUID) -> str:
    return f"course:{course_id}"


def _students_cache_key(course_id: UUID) -> str:
    return f"course:{course_id}:students"


class CourseService:
    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        cache: CachePort | None = None,
        *,
        course_ttl: int = 300,
        students_ttl: int = 120,
    ) -> None:
        self.uow_factory = uow_factory
        self.cache: CachePort = cache if cache is not None else NoopCacheAdapter()
        self.course_ttl = course_ttl
        self.students_ttl = students_ttl

    @property
    def _cache_active(self) -> bool:
        return not isinstance(self.cache, NoopCacheAdapter)

    async def create_course(
        self, actor: Actor, data: CourseCreate, idempotency_key: str
    ) -> tuple[Course, bool]:
        if actor.role != "admin":
            raise ForbiddenError("Only administrators can create courses")
        if data.professor_id <= 0:
            raise ConflictError("Professor identifier must be positive")
        body_hash = fingerprint(data)
        async with self.uow_factory() as uow:
            previous = await uow.idempotency.get(idempotency_key)
            if previous is not None:
                validate_replay(previous, actor, "create-course", body_hash)
                if previous.resource_type != "course":
                    raise ConflictError("Idempotency key belongs to a different resource")
                course = await uow.courses.get(UUID(previous.resource_id))
                if course is None:
                    raise NotFoundError("Idempotent resource no longer exists")
                return course, False
            course = Course(**data.model_dump())
            await uow.courses.add(course)
            await uow.idempotency.add(
                make_record(
                    idempotency_key, actor, "create-course", body_hash, "course", str(course.id)
                )
            )
            await uow.outbox.add(
                OutboxEvent(
                    aggregate_type="course",
                    aggregate_id=str(course.id),
                    event_type="course.created",
                    payload={"course_id": str(course.id), "professor_id": course.professor_id},
                )
            )
            await uow.commit()
            return course, True

    async def list_courses(
        self, actor: Actor, *, offset: int, limit: int, sort: str
    ) -> tuple[list[Course], int]:
        professor_id = actor.user_id if actor.role == "teacher" else None
        student_id = actor.user_id if actor.role == "student" else None
        student_visible_only = actor.role == "student"
        async with self.uow_factory() as uow:
            items = await uow.courses.list(
                offset=offset,
                limit=limit,
                sort=sort,
                professor_id=professor_id,
                student_id=student_id,
                student_visible_only=student_visible_only,
            )
            total = await uow.courses.count(
                professor_id=professor_id,
                student_id=student_id,
                student_visible_only=student_visible_only,
            )
            return items, total

    async def get_course_with_cache(self, actor: Actor, course_id: UUID) -> tuple[CourseRead, str]:
        """Cache-Aside read for a single course with full RBAC enforcement."""
        if self._cache_active:
            cached_raw = await self.cache.get(_course_cache_key(course_id))
            if cached_raw is not None:
                course_dto = CourseRead.model_validate_json(cached_raw)
                await self._authorize_cached_course(actor, course_dto)
                return course_dto, "HIT"

        async with self.uow_factory() as uow:
            course = await uow.courses.get(course_id)
            if course is None:
                raise NotFoundError("Course does not exist", code="COURSE_NOT_FOUND")
            await self._authorize_course(actor, course, uow)
            course_dto = CourseRead.model_validate(course)
            student_ids = [enrollment.student_id for enrollment in course.enrollments]

        if not self._cache_active:
            return course_dto, "BYPASS"

        await self.cache.set(
            _course_cache_key(course_id),
            course_dto.model_dump_json(),
            ttl_seconds=self.course_ttl,
        )
        await self.cache.set(
            _students_cache_key(course_id),
            json.dumps(sorted(student_ids)),
            ttl_seconds=self.students_ttl,
        )
        return course_dto, "MISS"

    async def get_course(self, actor: Actor, course_id: UUID) -> CourseRead:
        course_dto, _ = await self.get_course_with_cache(actor, course_id)
        return course_dto

    async def update_course(
        self, actor: Actor, course_id: UUID, data: CourseUpdate, *, replace: bool = False
    ) -> Course:
        async with self.uow_factory() as uow:
            course = await self._get_course_for_write(actor, course_id, uow)
            changes = data.model_dump(exclude_unset=True, exclude_none=True)
            if replace and not {"title", "description", "professor_id", "status"} <= changes.keys():
                raise ConflictError("PUT requires all course fields")
            if actor.role != "admin" and "professor_id" in changes:
                raise ForbiddenError("A teacher cannot transfer course ownership")
            for name, value in changes.items():
                setattr(course, name, value)
            await uow.commit()
        await self.cache.delete(_course_cache_key(course_id))
        return course

    async def delete_course(self, actor: Actor, course_id: UUID) -> None:
        if actor.role != "admin":
            raise ForbiddenError("Only administrators can delete courses")
        async with self.uow_factory() as uow:
            course = await uow.courses.get(course_id)
            if course is None:
                raise NotFoundError("Course does not exist", code="COURSE_NOT_FOUND")
            await uow.courses.delete(course)
            await uow.commit()
        await self.cache.delete(_course_cache_key(course_id), _students_cache_key(course_id))

    async def list_students_with_cache(
        self, actor: Actor, course_id: UUID
    ) -> tuple[list[int], str]:
        """Cache-Aside read for enrolled student IDs of a course."""
        _, course_cache_state = await self.get_course_with_cache(actor, course_id)
        if actor.role == "student":
            return [actor.user_id], course_cache_state

        if self._cache_active:
            cached_raw = await self.cache.get(_students_cache_key(course_id))
            if cached_raw is not None:
                return [int(item) for item in json.loads(cached_raw)], "HIT"

        async with self.uow_factory() as uow:
            students = await uow.courses.list_students(course_id)

        if not self._cache_active:
            return students, "BYPASS"

        await self.cache.set(
            _students_cache_key(course_id),
            json.dumps(students),
            ttl_seconds=self.students_ttl,
        )
        return students, "MISS"

    async def list_students(self, actor: Actor, course_id: UUID) -> list[int]:
        students, _ = await self.list_students_with_cache(actor, course_id)
        return students

    async def enroll(
        self, actor: Actor, course_id: UUID, student_id: int, idempotency_key: str
    ) -> tuple[Enrollment, bool]:
        if actor.role != "admin":
            raise ForbiddenError("Only administrators can change course enrollment")
        body_hash = fingerprint({"course_id": str(course_id), "student_id": student_id})
        async with self.uow_factory() as uow:
            previous = await uow.idempotency.get(idempotency_key)
            if previous is not None:
                validate_replay(previous, actor, "enroll-student", body_hash)
                existing = await uow.courses.get_enrollment(course_id, student_id)
                if existing is None:
                    raise NotFoundError("Enrollment no longer exists")
                return existing, False
            await self._course_or_404(course_id, uow)
            existing = await uow.courses.get_enrollment(course_id, student_id)
            if existing is not None:
                await uow.idempotency.add(
                    make_record(
                        idempotency_key,
                        actor,
                        "enroll-student",
                        body_hash,
                        "enrollment",
                        f"{course_id}:{student_id}",
                    )
                )
                await uow.commit()
                return existing, False
            enrollment = await uow.courses.enroll(course_id, student_id)
            await uow.idempotency.add(
                make_record(
                    idempotency_key,
                    actor,
                    "enroll-student",
                    body_hash,
                    "enrollment",
                    f"{course_id}:{student_id}",
                )
            )
            await uow.commit()
        await self.cache.delete(_students_cache_key(course_id))
        return enrollment, True

    async def unenroll(self, actor: Actor, course_id: UUID, student_id: int) -> None:
        if actor.role != "admin":
            raise ForbiddenError("Only administrators can change course enrollment")
        async with self.uow_factory() as uow:
            await self._course_or_404(course_id, uow)
            await uow.courses.unenroll(course_id, student_id)
            await uow.commit()
        await self.cache.delete(_students_cache_key(course_id))

    async def list_assignments(
        self, actor: Actor, course_id: UUID, *, offset: int, limit: int
    ) -> tuple[list[Assignment], int]:
        async with self.uow_factory() as uow:
            course = await self._course_or_404(course_id, uow)
            await self._authorize_course(actor, course, uow)
            assignments = await uow.assignments.list_for_course(
                course_id,
                offset=offset,
                limit=limit,
                published_only=actor.role == "student",
            )
            total = await uow.assignments.count_for_course(
                course_id, published_only=actor.role == "student"
            )
            return assignments, total

    async def create_assignment(
        self, actor: Actor, course_id: UUID, data: AssignmentCreate, idempotency_key: str
    ) -> tuple[Assignment, bool]:
        body_hash = fingerprint({"course_id": str(course_id), "assignment": data})
        async with self.uow_factory() as uow:
            previous = await uow.idempotency.get(idempotency_key)
            if previous is not None:
                validate_replay(previous, actor, "create-assignment", body_hash)
                if previous.resource_type != "assignment":
                    raise ConflictError("Idempotency key belongs to a different resource")
                assignment = await uow.assignments.get(UUID(previous.resource_id))
                if assignment is None:
                    raise NotFoundError("Idempotent resource no longer exists")
                return assignment, False
            course = await self._get_course_for_write(actor, course_id, uow)
            if course.status in {CourseStatus.ARCHIVED, CourseStatus.COMPLETED}:
                raise ConflictError("Cannot add an assignment to a completed or archived course")
            assignment = Assignment(course_id=course_id, **data.model_dump())
            await uow.assignments.add(assignment)
            await uow.idempotency.add(
                make_record(
                    idempotency_key,
                    actor,
                    "create-assignment",
                    body_hash,
                    "assignment",
                    str(assignment.id),
                )
            )
            await uow.commit()
            return assignment, True

    async def update_assignment(
        self, actor: Actor, assignment_id: UUID, data: AssignmentUpdate, *, replace: bool = False
    ) -> Assignment:
        async with self.uow_factory() as uow:
            assignment = await self._assignment_for_write(actor, assignment_id, uow)
            changes = data.model_dump(exclude_unset=True, exclude_none=True)
            required = {"title", "description", "status", "max_attempts"}
            if replace and not required <= changes.keys():
                raise ConflictError("PUT requires all assignment fields")
            for name, value in changes.items():
                setattr(assignment, name, value)
            await uow.commit()
            return assignment

    async def delete_assignment(self, actor: Actor, assignment_id: UUID) -> None:
        async with self.uow_factory() as uow:
            assignment = await self._assignment_for_write(actor, assignment_id, uow)
            await uow.assignments.delete(assignment)
            await uow.commit()

    async def _course_or_404(self, course_id: UUID, uow: UnitOfWork) -> Course:
        course = await uow.courses.get(course_id)
        if course is None:
            raise NotFoundError("Course does not exist", code="COURSE_NOT_FOUND")
        return course

    async def _authorize_course(self, actor: Actor, course: Course, uow: UnitOfWork) -> None:
        if actor.role == "admin":
            return
        if actor.role == "teacher" and course.professor_id == actor.user_id:
            return
        if (
            actor.role == "student"
            and course.status in {CourseStatus.PUBLISHED, CourseStatus.COMPLETED}
            and await uow.courses.enrollment_exists(course.id, actor.user_id)
        ):
            return
        raise NotFoundError("Course does not exist", code="COURSE_NOT_FOUND")

    async def _authorize_cached_course(self, actor: Actor, course: CourseRead) -> None:
        if actor.role == "admin":
            return
        if actor.role == "teacher" and course.professor_id == actor.user_id:
            return
        if actor.role == "student" and course.status in {
            CourseStatus.PUBLISHED,
            CourseStatus.COMPLETED,
        }:
            cached_students = await self.cache.get(_students_cache_key(course.id))
            if cached_students is not None:
                if actor.user_id in [int(item) for item in json.loads(cached_students)]:
                    return
                raise NotFoundError("Course does not exist", code="COURSE_NOT_FOUND")
            async with self.uow_factory() as uow:
                students = await uow.courses.list_students(course.id)
            await self.cache.set(
                _students_cache_key(course.id),
                json.dumps(students),
                ttl_seconds=self.students_ttl,
            )
            if actor.user_id in students:
                return
        raise NotFoundError("Course does not exist", code="COURSE_NOT_FOUND")

    async def _get_course_for_write(self, actor: Actor, course_id: UUID, uow: UnitOfWork) -> Course:
        course = await self._course_or_404(course_id, uow)
        if actor.role == "admin" or (
            actor.role == "teacher" and course.professor_id == actor.user_id
        ):
            return course
        raise ForbiddenError("Only the course owner or an administrator can edit it")

    async def _assignment_for_write(
        self, actor: Actor, assignment_id: UUID, uow: UnitOfWork
    ) -> Assignment:
        assignment = await uow.assignments.get(assignment_id)
        if assignment is None:
            raise NotFoundError("Assignment does not exist", code="ASSIGNMENT_NOT_FOUND")
        await self._get_course_for_write(actor, assignment.course_id, uow)
        return assignment
