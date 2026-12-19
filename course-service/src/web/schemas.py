"""Validated HTTP request and response models."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.infrastructure.db.models import AssignmentStatus, CourseStatus, SubmissionStatus


class BaseSchemaModel(BaseModel):
    model_config = ConfigDict(from_attributes=True, validate_assignment=True, populate_by_name=True)


class ServiceInfo(BaseSchemaModel):
    healthy: bool = True
    database: str = "ok"
    checker: str = "not_configured"
    cache: str = "memory"


class CourseCreate(BaseModel):
    title: str = Field(min_length=16, max_length=256)
    description: str = Field(min_length=64, max_length=2048)
    professor_id: int = Field(gt=0)
    status: CourseStatus = CourseStatus.DRAFT


class CourseUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=16, max_length=256)
    description: str | None = Field(default=None, min_length=64, max_length=2048)
    professor_id: int | None = Field(default=None, gt=0)
    status: CourseStatus | None = None


class CourseRead(BaseSchemaModel):
    id: UUID
    title: str
    description: str
    professor_id: int
    status: CourseStatus
    created_at: datetime
    updated_at: datetime


class CourseStudentsRead(BaseSchemaModel):
    course_id: UUID
    student_ids: list[int]


class AssignmentCreate(BaseModel):
    title: str = Field(min_length=5, max_length=256)
    description: str = Field(min_length=16, max_length=2048)
    status: AssignmentStatus = AssignmentStatus.DRAFT
    max_attempts: int = Field(default=3, ge=1, le=20)


class AssignmentUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=5, max_length=256)
    description: str | None = Field(default=None, min_length=16, max_length=2048)
    status: AssignmentStatus | None = None
    max_attempts: int | None = Field(default=None, ge=1, le=20)


class AssignmentRead(BaseSchemaModel):
    id: UUID
    course_id: UUID
    title: str
    description: str
    status: AssignmentStatus
    max_attempts: int
    created_at: datetime


class EnrollmentRead(BaseSchemaModel):
    course_id: UUID
    student_id: int
    enrolled_at: datetime


class SubmissionCreate(BaseModel):
    assignment_id: UUID
    language: str = Field(min_length=1, max_length=32)
    source_code: str = Field(min_length=1, max_length=200_000)


class ReviewRead(BaseSchemaModel):
    id: UUID
    submission_id: UUID
    reviewer_id: int
    score: float
    feedback: str
    created_at: datetime


class SubmissionRead(BaseSchemaModel):
    id: UUID
    assignment_id: UUID
    student_id: int
    attempt_number: int
    language: str
    source_code: str
    status: SubmissionStatus
    checker_job_id: str | None
    checker_result: dict[str, Any] | None
    created_at: datetime
    review: ReviewRead | None = None


class ReviewCreate(BaseModel):
    score: float = Field(ge=0, le=100)
    feedback: str = Field(min_length=1, max_length=4096)


class Pagination(BaseModel):
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)
    total: int = Field(ge=0)


class Page[T](BaseModel):
    data: list[T]
    pagination: Pagination


class ProblemDetail(BaseModel):
    code: str
    message: str
    status: int
    path: str
    request_id: str


class CheckerWebhook(BaseModel):
    event_id: str = Field(min_length=1, max_length=128)
    submission_id: UUID
    status: SubmissionStatus
    job_id: str | None = Field(default=None, max_length=128)
    result: dict[str, Any] | None = None


class WebhookAck(BaseModel):
    accepted: bool
    duplicate: bool
