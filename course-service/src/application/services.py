"""Business use cases. HTTP and SQLAlchemy details stay behind ports."""

import logging
from uuid import UUID

from sqlalchemy.exc import IntegrityError

from src.application.idempotency import fingerprint, make_record, validate_replay
from src.domain.errors import ConflictError, ForbiddenError, NotFoundError
from src.domain.ports import Checker, UnitOfWorkFactory
from src.infrastructure.db.models import (
    Assignment,
    AssignmentStatus,
    Course,
    CourseStatus,
    Review,
    Submission,
    SubmissionStatus,
)
from src.web.auth import Actor
from src.web.schemas import (
    AssignmentCreate,
    AssignmentUpdate,
    CourseCreate,
    CourseUpdate,
    ReviewCreate,
    SubmissionCreate,
)

logger = logging.getLogger(__name__)


class CourseService:
    def __init__(self, uow_factory: UnitOfWorkFactory) -> None:
        self.uow_factory = uow_factory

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
                make_record(idempotency_key, actor, "create-course", body_hash, "course", str(course.id))
            )
            await uow.commit()
            return course, True

    async def list_courses(
        self, actor: Actor, *, offset: int, limit: int, sort: str
    ) -> tuple[list[Course], int]:
        professor_id = actor.user_id if actor.role == "teacher" else None
        student_id = actor.user_id if actor.role == "student" else None
        published_only = actor.role == "student"
        async with self.uow_factory() as uow:
            items = await uow.courses.list(
                offset=offset,
                limit=limit,
                sort=sort,
                professor_id=professor_id,
                student_id=student_id,
                published_only=published_only,
            )
            total = await uow.courses.count(
                professor_id=professor_id,
                student_id=student_id,
                published_only=published_only,
            )
            return items, total

    async def get_course(self, actor: Actor, course_id: UUID) -> Course:
        async with self.uow_factory() as uow:
            course = await uow.courses.get(course_id)
            if course is None:
                raise NotFoundError("Course does not exist", code="COURSE_NOT_FOUND")
            await self._authorize_course(actor, course, uow)
            return course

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

    async def list_students(self, actor: Actor, course_id: UUID) -> list[int]:
        async with self.uow_factory() as uow:
            course = await self._course_or_404(course_id, uow)
            await self._authorize_course(actor, course, uow)
            if actor.role == "student":
                return [actor.user_id]
            return await uow.courses.list_students(course_id)

    async def enroll(
        self, actor: Actor, course_id: UUID, student_id: int, idempotency_key: str
    ) -> bool:
        if actor.role != "admin":
            raise ForbiddenError("Only administrators can change course enrollment")
        body_hash = fingerprint({"course_id": str(course_id), "student_id": student_id})
        async with self.uow_factory() as uow:
            previous = await uow.idempotency.get(idempotency_key)
            if previous is not None:
                validate_replay(previous, actor, "enroll-student", body_hash)
                return False
            await self._course_or_404(course_id, uow)
            if await uow.courses.enrollment_exists(course_id, student_id):
                await uow.idempotency.add(
                    make_record(idempotency_key, actor, "enroll-student", body_hash, "enrollment", f"{course_id}:{student_id}")
                )
                await uow.commit()
                return False
            await uow.courses.enroll(course_id, student_id)
            await uow.idempotency.add(
                make_record(idempotency_key, actor, "enroll-student", body_hash, "enrollment", f"{course_id}:{student_id}")
            )
            await uow.commit()
            return True

    async def unenroll(self, actor: Actor, course_id: UUID, student_id: int) -> None:
        if actor.role != "admin":
            raise ForbiddenError("Only administrators can change course enrollment")
        async with self.uow_factory() as uow:
            await self._course_or_404(course_id, uow)
            await uow.courses.unenroll(course_id, student_id)
            await uow.commit()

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
            if course.status == CourseStatus.ARCHIVED:
                raise ConflictError("Cannot add an assignment to an archived course")
            assignment = Assignment(course_id=course_id, **data.model_dump())
            await uow.assignments.add(assignment)
            await uow.idempotency.add(
                make_record(idempotency_key, actor, "create-assignment", body_hash, "assignment", str(assignment.id))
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

    async def _course_or_404(self, course_id: UUID, uow) -> Course:
        course = await uow.courses.get(course_id)
        if course is None:
            raise NotFoundError("Course does not exist", code="COURSE_NOT_FOUND")
        return course

    async def _authorize_course(self, actor: Actor, course: Course, uow) -> None:
        if actor.role == "admin":
            return
        if actor.role == "teacher" and course.professor_id == actor.user_id:
            return
        if (
            actor.role == "student"
            and course.status == CourseStatus.PUBLISHED
            and await uow.courses.enrollment_exists(course.id, actor.user_id)
        ):
            return
        raise NotFoundError("Course does not exist", code="COURSE_NOT_FOUND")

    async def _get_course_for_write(self, actor: Actor, course_id: UUID, uow) -> Course:
        course = await self._course_or_404(course_id, uow)
        if actor.role == "admin" or (actor.role == "teacher" and course.professor_id == actor.user_id):
            return course
        raise ForbiddenError("Only the course owner or an administrator can edit it")

    async def _assignment_for_write(self, actor: Actor, assignment_id: UUID, uow) -> Assignment:
        assignment = await uow.assignments.get(assignment_id)
        if assignment is None:
            raise NotFoundError("Assignment does not exist", code="ASSIGNMENT_NOT_FOUND")
        await self._get_course_for_write(actor, assignment.course_id, uow)
        return assignment


class SubmissionService:
    def __init__(self, uow_factory: UnitOfWorkFactory, checker: Checker) -> None:
        self.uow_factory = uow_factory
        self.checker = checker

    async def submit(
        self, actor: Actor, data: SubmissionCreate, idempotency_key: str
    ) -> tuple[Submission, bool]:
        if actor.role != "student":
            raise ForbiddenError("Only students can submit assignments")
        body_hash = fingerprint(data)
        async with self.uow_factory() as uow:
            previous = await uow.idempotency.get(idempotency_key)
            if previous is not None:
                validate_replay(previous, actor, "create-submission", body_hash)
                if previous.resource_type != "submission":
                    raise ConflictError("Idempotency key belongs to a different resource")
                existing = await uow.submissions.get(UUID(previous.resource_id))
                if existing is None:
                    raise NotFoundError("Idempotent submission no longer exists")
                return existing, False
            assignment = await uow.assignments.get(data.assignment_id)
            if assignment is None or assignment.status != AssignmentStatus.PUBLISHED:
                raise NotFoundError("Published assignment does not exist", code="ASSIGNMENT_NOT_FOUND")
            course = assignment.course
            if course.status != CourseStatus.PUBLISHED:
                raise NotFoundError("Published assignment does not exist", code="ASSIGNMENT_NOT_FOUND")
            if not await uow.courses.enrollment_exists(course.id, actor.user_id):
                raise ForbiddenError("Student is not enrolled in this course")
            latest = await uow.submissions.latest_for_assignment(data.assignment_id, actor.user_id)
            if latest is not None and latest.attempt_number >= assignment.max_attempts:
                raise ConflictError("Maximum number of submission attempts reached", code="ATTEMPTS_EXHAUSTED")
            submission = Submission(
                assignment_id=data.assignment_id,
                student_id=actor.user_id,
                attempt_number=(latest.attempt_number + 1) if latest else 1,
                idempotency_key=idempotency_key,
                language=data.language,
                source_code=data.source_code,
                status=SubmissionStatus.PENDING,
            )
            try:
                await uow.submissions.add(submission)
                await uow.idempotency.add(
                    make_record(idempotency_key, actor, "create-submission", body_hash, "submission", str(submission.id))
                )
                await uow.commit()
            except IntegrityError as error:
                await uow.rollback()
                duplicate_record = await uow.idempotency.get(idempotency_key)
                if duplicate_record is not None:
                    validate_replay(duplicate_record, actor, "create-submission", body_hash)
                    duplicate = await uow.submissions.get(UUID(duplicate_record.resource_id))
                    if duplicate is not None:
                        return duplicate, False
                duplicate = await uow.submissions.get_by_idempotency_key(actor.user_id, idempotency_key)
                if duplicate is not None:
                    return duplicate, False
                raise ConflictError("Submission conflicts with an existing attempt") from error

        try:
            checker_result = await self.checker.check(
                submission_id=submission.id,
                source_code=data.source_code,
                language=data.language,
            )
        except Exception as error:
            logger.warning("Submission %s checker call failed: %s", submission.id, error)
            async with self.uow_factory() as uow:
                stored = await uow.submissions.get(submission.id)
                if stored is not None:
                    stored.status = SubmissionStatus.FAILED
                    stored.checker_result = {"error": "CHECKER_UNAVAILABLE"}
                    await uow.commit()
                    submission = stored
        else:
            async with self.uow_factory() as uow:
                stored = await uow.submissions.get(submission.id)
                if stored is not None:
                    if checker_result is None:
                        stored.status = SubmissionStatus.SUBMITTED
                    else:
                        stored.checker_job_id = checker_result.get("job_id")
                        stored.status = SubmissionStatus(
                            checker_result.get("status", SubmissionStatus.PROCESSING)
                        )
                        stored.checker_result = checker_result.get("result")
                    await uow.commit()
                    submission = stored
        return submission, True

    async def get(self, actor: Actor, submission_id: UUID) -> Submission:
        async with self.uow_factory() as uow:
            submission = await uow.submissions.get(submission_id)
            if submission is None:
                raise NotFoundError("Submission does not exist", code="SUBMISSION_NOT_FOUND")
            if actor.role == "admin" or (
                actor.role == "student" and submission.student_id == actor.user_id
            ) or (
                actor.role == "teacher"
                and submission.assignment.course.professor_id == actor.user_id
            ):
                return submission
            raise NotFoundError("Submission does not exist", code="SUBMISSION_NOT_FOUND")

    async def list_mine(
        self, actor: Actor, *, offset: int, limit: int
    ) -> tuple[list[Submission], int]:
        if actor.role != "student":
            raise ForbiddenError("This endpoint is for students")
        async with self.uow_factory() as uow:
            items = await uow.submissions.list_for_student(actor.user_id, offset=offset, limit=limit)
            total = await uow.submissions.count_for_student(actor.user_id)
            return items, total

    async def review(
        self, actor: Actor, submission_id: UUID, data: ReviewCreate, idempotency_key: str
    ) -> Review:
        if actor.role not in {"teacher", "admin"}:
            raise ForbiddenError("Only teachers can review submissions")
        body_hash = fingerprint({"submission_id": str(submission_id), "review": data})
        async with self.uow_factory() as uow:
            previous = await uow.idempotency.get(idempotency_key)
            if previous is not None:
                validate_replay(previous, actor, "create-review", body_hash)
                if previous.resource_type != "review":
                    raise ConflictError("Idempotency key belongs to a different resource")
                review = await uow.reviews.get_for_submission(UUID(previous.resource_id))
                if review is None:
                    raise NotFoundError("Idempotent review no longer exists")
                return review
            submission = await uow.submissions.get(submission_id)
            if submission is None:
                raise NotFoundError("Submission does not exist", code="SUBMISSION_NOT_FOUND")
            if actor.role == "teacher" and submission.assignment.course.professor_id != actor.user_id:
                raise ForbiddenError("Teacher does not own this course")
            if submission.status not in {SubmissionStatus.COMPLETED, SubmissionStatus.FAILED}:
                raise ConflictError("Submission must finish checking before review")
            if await uow.reviews.get_for_submission(submission_id) is not None:
                raise ConflictError("Submission already has a review", code="REVIEW_EXISTS")
            review = Review(
                submission_id=submission_id,
                reviewer_id=actor.user_id,
                score=data.score,
                feedback=data.feedback,
            )
            await uow.reviews.add(review)
            await uow.idempotency.add(
                make_record(idempotency_key, actor, "create-review", body_hash, "review", str(submission_id))
            )
            await uow.commit()
            return review

    async def apply_webhook(self, event) -> bool:
        async with self.uow_factory() as uow:
            if await uow.webhooks.exists(event.event_id):
                return False
            submission = await uow.submissions.get(event.submission_id)
            if submission is None:
                raise NotFoundError("Submission does not exist", code="SUBMISSION_NOT_FOUND")
            await uow.webhooks.add(event.event_id)
            submission.status = event.status
            submission.checker_job_id = event.job_id or submission.checker_job_id
            submission.checker_result = event.result
            await uow.commit()
            return True
