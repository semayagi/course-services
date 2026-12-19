"""Submission, automated check dispatch, review, and webhook use cases."""

from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy.exc import IntegrityError

from src.application.idempotency import fingerprint, make_record, validate_replay
from src.domain.errors import ConflictError, ForbiddenError, NotFoundError
from src.domain.ports import Checker, SubmissionTaskDispatcher, UnitOfWorkFactory
from src.infrastructure.db.models import (
    AssignmentStatus,
    CourseStatus,
    OutboxEvent,
    Review,
    Submission,
    SubmissionStatus,
)
from src.web.auth import Actor
from src.web.schemas import CheckerWebhook, ReviewCreate, SubmissionCreate

logger = logging.getLogger(__name__)


class SubmissionService:
    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        checker: Checker,
        task_dispatcher: SubmissionTaskDispatcher | None = None,
    ) -> None:
        self.uow_factory = uow_factory
        self.checker = checker
        self.task_dispatcher = task_dispatcher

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
                raise NotFoundError(
                    "Published assignment does not exist", code="ASSIGNMENT_NOT_FOUND"
                )
            course = assignment.course
            if course.status != CourseStatus.PUBLISHED:
                raise NotFoundError(
                    "Published assignment does not exist", code="ASSIGNMENT_NOT_FOUND"
                )
            if not await uow.courses.enrollment_exists(course.id, actor.user_id):
                raise ForbiddenError("Student is not enrolled in this course")
            latest = await uow.submissions.latest_for_assignment(data.assignment_id, actor.user_id)
            if latest is not None and latest.attempt_number >= assignment.max_attempts:
                raise ConflictError(
                    "Maximum number of submission attempts reached", code="ATTEMPTS_EXHAUSTED"
                )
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
                    make_record(
                        idempotency_key,
                        actor,
                        "create-submission",
                        body_hash,
                        "submission",
                        str(submission.id),
                    )
                )
                await uow.outbox.add(
                    OutboxEvent(
                        aggregate_type="submission",
                        aggregate_id=str(submission.id),
                        event_type="submission.created",
                        payload={
                            "submission_id": str(submission.id),
                            "assignment_id": str(submission.assignment_id),
                            "student_id": submission.student_id,
                            "attempt_number": submission.attempt_number,
                        },
                    )
                )
                await uow.commit()
                reloaded = await uow.submissions.get(submission.id)
                if reloaded is not None:
                    submission = reloaded
            except IntegrityError as error:
                await uow.rollback()
                duplicate_record = await uow.idempotency.get(idempotency_key)
                if duplicate_record is not None:
                    validate_replay(duplicate_record, actor, "create-submission", body_hash)
                    duplicate = await uow.submissions.get(UUID(duplicate_record.resource_id))
                    if duplicate is not None:
                        return duplicate, False
                duplicate = await uow.submissions.get_by_idempotency_key(
                    actor.user_id, idempotency_key
                )
                if duplicate is not None:
                    return duplicate, False
                raise ConflictError("Submission conflicts with an existing attempt") from error

        if self.task_dispatcher is not None:
            try:
                self.task_dispatcher.enqueue_submission_check(
                    submission_id=submission.id,
                    source_code=data.source_code,
                    language=data.language,
                    idempotency_key=idempotency_key,
                )
                return submission, True
            except Exception as error:  # noqa: BLE001
                logger.warning(
                    "Failed to enqueue submission %s via broker, falling back in-process: %s",
                    submission.id,
                    error,
                )

        submission = await self._dispatch_to_checker(submission, data)
        return submission, True

    async def _dispatch_to_checker(
        self, submission: Submission, data: SubmissionCreate
    ) -> Submission:
        try:
            checker_result = await self.checker.check(
                submission_id=submission.id,
                source_code=data.source_code,
                language=data.language,
            )
        except Exception as error:  # noqa: BLE001
            logger.warning("Submission %s checker call failed: %s", submission.id, error)
            async with self.uow_factory() as uow:
                stored = await uow.submissions.get(submission.id)
                if stored is not None:
                    stored.status = SubmissionStatus.FAILED
                    stored.checker_result = {"error": "CHECKER_UNAVAILABLE"}
                    await uow.commit()
                    return stored
            return submission

        async with self.uow_factory() as uow:
            stored = await uow.submissions.get(submission.id)
            if stored is not None:
                if checker_result is None:
                    stored.status = SubmissionStatus.SUBMITTED
                else:
                    stored.checker_job_id = checker_result.job_id
                    stored.status = checker_result.status
                    stored.checker_result = checker_result.result
                await uow.commit()
                return stored
        return submission

    async def get(self, actor: Actor, submission_id: UUID) -> Submission:
        async with self.uow_factory() as uow:
            submission = await uow.submissions.get(submission_id)
            if submission is None:
                raise NotFoundError("Submission does not exist", code="SUBMISSION_NOT_FOUND")
            if (
                actor.role == "admin"
                or (actor.role == "student" and submission.student_id == actor.user_id)
                or (
                    actor.role == "teacher"
                    and submission.assignment.course.professor_id == actor.user_id
                )
            ):
                return submission
            raise NotFoundError("Submission does not exist", code="SUBMISSION_NOT_FOUND")

    async def list_mine(
        self, actor: Actor, *, offset: int, limit: int
    ) -> tuple[list[Submission], int]:
        if actor.role != "student":
            raise ForbiddenError("This endpoint is for students")
        async with self.uow_factory() as uow:
            items = await uow.submissions.list_for_student(
                actor.user_id, offset=offset, limit=limit
            )
            total = await uow.submissions.count_for_student(actor.user_id)
            return items, total

    async def review(
        self, actor: Actor, submission_id: UUID, data: ReviewCreate, idempotency_key: str
    ) -> tuple[Review, bool]:
        if actor.role not in {"teacher", "admin"}:
            raise ForbiddenError("Only teachers can review submissions")
        body_hash = fingerprint({"submission_id": str(submission_id), "review": data})
        async with self.uow_factory() as uow:
            previous = await uow.idempotency.get(idempotency_key)
            if previous is not None:
                validate_replay(previous, actor, "create-review", body_hash)
                if previous.resource_type != "review":
                    raise ConflictError("Idempotency key belongs to a different resource")
                existing_review = await uow.reviews.get_for_submission(UUID(previous.resource_id))
                if existing_review is None:
                    raise NotFoundError("Idempotent review no longer exists")
                return existing_review, False
            submission = await uow.submissions.get(submission_id)
            if submission is None:
                raise NotFoundError("Submission does not exist", code="SUBMISSION_NOT_FOUND")
            if (
                actor.role == "teacher"
                and submission.assignment.course.professor_id != actor.user_id
            ):
                raise ForbiddenError("Teacher does not own this course")
            if submission.status not in {
                SubmissionStatus.SUBMITTED,
                SubmissionStatus.COMPLETED,
                SubmissionStatus.FAILED,
            }:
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
                make_record(
                    idempotency_key,
                    actor,
                    "create-review",
                    body_hash,
                    "review",
                    str(submission_id),
                )
            )
            await uow.outbox.add(
                OutboxEvent(
                    aggregate_type="review",
                    aggregate_id=str(review.id),
                    event_type="review.created",
                    payload={
                        "review_id": str(review.id),
                        "submission_id": str(submission_id),
                        "score": review.score,
                    },
                )
            )
            await uow.commit()
            return review, True

    async def apply_webhook(self, event: CheckerWebhook) -> bool:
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
