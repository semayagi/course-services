"""Versioned REST API for the course platform."""

import hashlib
import hmac
import logging
import time
from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import text

from src.application.services import CourseService, SubmissionService
from src.core.config import Settings
from src.domain.errors import DomainError
from src.web.auth import Actor, current_actor
from src.web.schemas import (
    AssignmentCreate,
    AssignmentRead,
    AssignmentUpdate,
    CheckerWebhook,
    CourseCreate,
    CourseRead,
    CourseUpdate,
    EnrollmentRead,
    Page,
    ProblemDetail,
    ReviewCreate,
    ReviewRead,
    ServiceInfo,
    SubmissionCreate,
    SubmissionRead,
)

logger = logging.getLogger(__name__)
api_router = APIRouter(prefix="/api/v1")
service_router = APIRouter(prefix="/service", tags=["service"])

ActorDependency = Annotated[Actor, Depends(current_actor)]
IdempotencyHeader = Annotated[
    UUID,
    Header(alias="Idempotency-Key", description="Unique UUID for safely retrying this POST request."),
]


def get_course_service(request: Request) -> CourseService:
    return CourseService(request.app.state.unit_of_work_factory)


def get_submission_service(request: Request) -> SubmissionService:
    return SubmissionService(request.app.state.unit_of_work_factory, request.app.state.checker)


CourseServiceDependency = Annotated[CourseService, Depends(get_course_service)]
SubmissionServiceDependency = Annotated[SubmissionService, Depends(get_submission_service)]


def _page(data, offset: int, limit: int, total: int):
    return {"data": data, "pagination": {"offset": offset, "limit": limit, "total": total}}


def _problem(request: Request, code: str, message: str, status_code: int, headers=None) -> JSONResponse:
    body = ProblemDetail(
        code=code,
        message=message,
        status=status_code,
        path=request.url.path,
        request_id=getattr(request.state, "request_id", "unknown"),
    )
    return JSONResponse(
        status_code=status_code,
        content=body.model_dump(mode="json"),
        media_type="application/problem+json",
        headers=headers,
    )


async def handle_domain_error(request: Request, error: DomainError) -> JSONResponse:
    return _problem(request, error.code, str(error), error.status_code)


async def handle_http_error(request: Request, error: HTTPException) -> JSONResponse:
    detail = error.detail
    code = "HTTP_ERROR"
    message = str(detail)
    if isinstance(detail, dict):
        code = str(detail.get("code", code))
        message = str(detail.get("message", message))
    return _problem(request, code, message, error.status_code, error.headers)


async def handle_validation_error(request: Request, error) -> JSONResponse:
    issues = [
        f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
        for item in error.errors()
    ]
    return _problem(request, "VALIDATION_ERROR", "; ".join(issues), 422)


@service_router.get("/", response_model=ServiceInfo, summary="Check service and database health")
async def info(request: Request) -> ServiceInfo:
    async with request.app.state.session_factory() as session:
        await session.execute(text("SELECT 1"))
    checker_state = "configured" if request.app.state.settings.checker_base_url else "not_configured"
    return ServiceInfo(healthy=True, database="ok", checker=checker_state)


@api_router.post("/courses", response_model=CourseRead, status_code=201, tags=["courses"])
async def create_course(
    data: CourseCreate,
    response: Response,
    actor: ActorDependency,
    key: IdempotencyHeader,
    service: CourseServiceDependency,
):
    course, created = await service.create_course(actor, data, str(key))
    if not created:
        response.status_code = 200
    return course


@api_router.get("/courses", response_model=Page[CourseRead], tags=["courses"])
async def list_courses(
    actor: ActorDependency,
    service: CourseServiceDependency,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
    sort: Annotated[str, Query(pattern=r"^(created_at|updated_at|title)(?::(asc|desc))?$")] = "created_at:desc",
):
    items, total = await service.list_courses(actor, offset=offset, limit=limit, sort=sort)
    return _page(items, offset, limit, total)


@api_router.get("/courses/{course_id}", response_model=CourseRead, tags=["courses"])
async def get_course(course_id: UUID, actor: ActorDependency, service: CourseServiceDependency):
    return await service.get_course(actor, course_id)


@api_router.patch("/courses/{course_id}", response_model=CourseRead, tags=["courses"])
async def patch_course(
    course_id: UUID, data: CourseUpdate, actor: ActorDependency, service: CourseServiceDependency
):
    return await service.update_course(actor, course_id, data)


@api_router.put("/courses/{course_id}", response_model=CourseRead, tags=["courses"])
async def put_course(
    course_id: UUID, data: CourseUpdate, actor: ActorDependency, service: CourseServiceDependency
):
    return await service.update_course(actor, course_id, data, replace=True)


@api_router.delete("/courses/{course_id}", status_code=204, tags=["courses"])
async def delete_course(course_id: UUID, actor: ActorDependency, service: CourseServiceDependency):
    await service.delete_course(actor, course_id)


@api_router.get("/courses/{course_id}/students", tags=["courses"])
async def list_course_students(
    course_id: UUID, actor: ActorDependency, service: CourseServiceDependency
):
    return {"course_id": course_id, "student_ids": await service.list_students(actor, course_id)}


@api_router.post(
    "/courses/{course_id}/students/{student_id}", response_model=EnrollmentRead,
    status_code=201, tags=["courses"],
)
async def enroll_student(
    course_id: UUID,
    student_id: Annotated[int, Path(gt=0)],
    response: Response,
    actor: ActorDependency,
    key: IdempotencyHeader,
    service: CourseServiceDependency,
):
    created = await service.enroll(actor, course_id, student_id, str(key))
    if not created:
        response.status_code = 200
    return EnrollmentRead(
        course_id=course_id,
        student_id=student_id,
        enrolled_at=datetime.now(timezone.utc),
    )


@api_router.delete("/courses/{course_id}/students/{student_id}", status_code=204, tags=["courses"])
async def unenroll_student(
    course_id: UUID,
    student_id: Annotated[int, Path(gt=0)],
    actor: ActorDependency,
    service: CourseServiceDependency,
):
    await service.unenroll(actor, course_id, student_id)


@api_router.get(
    "/courses/{course_id}/assignments", response_model=Page[AssignmentRead], tags=["assignments"]
)
async def list_assignments(
    course_id: UUID,
    actor: ActorDependency,
    service: CourseServiceDependency,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
):
    items, total = await service.list_assignments(actor, course_id, offset=offset, limit=limit)
    return _page(items, offset, limit, total)


@api_router.post(
    "/courses/{course_id}/assignments", response_model=AssignmentRead,
    status_code=201, tags=["assignments"],
)
async def create_assignment(
    course_id: UUID,
    data: AssignmentCreate,
    response: Response,
    actor: ActorDependency,
    key: IdempotencyHeader,
    service: CourseServiceDependency,
):
    assignment, created = await service.create_assignment(actor, course_id, data, str(key))
    if not created:
        response.status_code = 200
    return assignment


@api_router.patch("/assignments/{assignment_id}", response_model=AssignmentRead, tags=["assignments"])
async def patch_assignment(
    assignment_id: UUID, data: AssignmentUpdate, actor: ActorDependency, service: CourseServiceDependency
):
    return await service.update_assignment(actor, assignment_id, data)


@api_router.put("/assignments/{assignment_id}", response_model=AssignmentRead, tags=["assignments"])
async def put_assignment(
    assignment_id: UUID, data: AssignmentUpdate, actor: ActorDependency, service: CourseServiceDependency
):
    return await service.update_assignment(actor, assignment_id, data, replace=True)


@api_router.delete("/assignments/{assignment_id}", status_code=204, tags=["assignments"])
async def delete_assignment(
    assignment_id: UUID, actor: ActorDependency, service: CourseServiceDependency
):
    await service.delete_assignment(actor, assignment_id)


@api_router.post("/submissions", response_model=SubmissionRead, status_code=201, tags=["submissions"])
async def create_submission(
    data: SubmissionCreate,
    response: Response,
    actor: ActorDependency,
    key: IdempotencyHeader,
    service: SubmissionServiceDependency,
):
    submission, created = await service.submit(actor, data, str(key))
    if not created:
        response.status_code = 200
    return submission


@api_router.get("/submissions/me", response_model=Page[SubmissionRead], tags=["submissions"])
async def list_my_submissions(
    actor: ActorDependency,
    service: SubmissionServiceDependency,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
):
    items, total = await service.list_mine(actor, offset=offset, limit=limit)
    return _page(items, offset, limit, total)


@api_router.get("/submissions/{submission_id}", response_model=SubmissionRead, tags=["submissions"])
async def get_submission(
    submission_id: UUID, actor: ActorDependency, service: SubmissionServiceDependency
):
    return await service.get(actor, submission_id)


@api_router.post(
    "/submissions/{submission_id}/review", response_model=ReviewRead,
    status_code=201, tags=["reviews"],
)
async def create_review(
    submission_id: UUID,
    data: ReviewCreate,
    actor: ActorDependency,
    key: IdempotencyHeader,
    service: SubmissionServiceDependency,
):
    return await service.review(actor, submission_id, data, str(key))


@api_router.post("/webhooks/plagiarism", status_code=202, tags=["integrations"])
async def plagiarism_webhook(
    request: Request,
    service: SubmissionServiceDependency,
    timestamp: Annotated[str, Header(alias="X-Webhook-Timestamp")],
    signature: Annotated[str, Header(alias="X-Webhook-Signature")],
):
    settings: Settings = request.app.state.settings
    try:
        signed_at = int(timestamp)
    except ValueError as error:
        raise HTTPException(
            status_code=401,
            detail={"code": "WEBHOOK_INVALID", "message": "Invalid timestamp"},
        ) from error
    if abs(int(time.time()) - signed_at) > settings.webhook_clock_skew_seconds:
        raise HTTPException(
            status_code=401,
            detail={"code": "WEBHOOK_EXPIRED", "message": "Webhook timestamp is stale"},
        )
    raw_body = await request.body()
    expected = hmac.new(
        settings.webhook_secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256
    ).hexdigest()
    supplied = signature.removeprefix("sha256=")
    if not hmac.compare_digest(supplied, expected):
        raise HTTPException(
            status_code=401,
            detail={"code": "WEBHOOK_INVALID", "message": "Invalid signature"},
        )
    try:
        event = CheckerWebhook.model_validate_json(raw_body)
    except ValidationError as error:
        raise HTTPException(
            status_code=422,
            detail={"code": "WEBHOOK_INVALID", "message": "Invalid webhook body"},
        ) from error
    processed = await service.apply_webhook(event)
    return {"accepted": True, "duplicate": not processed}
