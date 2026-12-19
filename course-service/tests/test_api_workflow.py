"""Labs 2 & 3 end-to-end API tests: CRUD, RBAC, JWT, idempotency, pagination, and attempts."""

from __future__ import annotations

from uuid import uuid4

import httpx2 as httpx
import pytest

from src.core.config import Settings
from tests.conftest import make_auth_headers

pytestmark = pytest.mark.unit

COURSE_DESC = (
    "Подробный практический курс по разработке надежных backend-сервисов на Python, "
    "FastAPI, SQLAlchemy и Alembic."
)


@pytest.mark.asyncio
async def test_jwt_missing_invalid_expired_and_professor_alias(
    client: httpx.AsyncClient, settings: Settings
) -> None:
    missing = await client.get("/api/v1/courses")
    assert missing.status_code == 401
    assert missing.json()["code"] == "TOKEN_MISSING"

    invalid = await client.get(
        "/api/v1/courses", headers={"Authorization": "Bearer not.a.valid.jwt"}
    )
    assert invalid.status_code == 401
    assert invalid.json()["code"] == "TOKEN_INVALID"

    expired_headers = make_auth_headers(settings, user_id=1, role="teacher", expires_in=-10)
    expired = await client.get("/api/v1/courses", headers=expired_headers)
    assert expired.status_code == 401
    assert expired.json()["code"] == "TOKEN_EXPIRED"

    # Lab 2 uses role="professor" and admin sub="0"
    prof_headers = make_auth_headers(settings, user_id=1, role="professor")
    prof_resp = await client.get("/api/v1/courses", headers=prof_headers)
    assert prof_resp.status_code == 200

    admin0_headers = make_auth_headers(settings, user_id=0, role="admin")
    admin0_resp = await client.get("/api/v1/courses", headers=admin0_headers)
    assert admin0_resp.status_code == 200


@pytest.mark.asyncio
async def test_full_course_assignment_submission_review_lifecycle(
    client: httpx.AsyncClient, settings: Settings
) -> None:
    admin = make_auth_headers(settings, user_id=0, role="admin")
    teacher = make_auth_headers(settings, user_id=1, role="professor")
    other_teacher = make_auth_headers(settings, user_id=2, role="teacher")
    student = make_auth_headers(settings, user_id=10, role="student")
    outsider = make_auth_headers(settings, user_id=11, role="student")

    # 1. Student cannot create a course
    forbidden = await client.post(
        "/api/v1/courses",
        headers={**student, "Idempotency-Key": str(uuid4())},
        json={
            "title": "Backend-разработка на Python",
            "description": COURSE_DESC,
            "professor_id": 1,
            "status": "PUBLISHED",
        },
    )
    assert forbidden.status_code == 403

    # 2. Admin creates course + idempotent replay + conflict on mutated body
    course_key = str(uuid4())
    course_payload = {
        "title": "Backend-разработка на Python",
        "description": COURSE_DESC,
        "professor_id": 1,
        "status": "PUBLISHED",
    }
    created = await client.post(
        "/api/v1/courses",
        headers={**admin, "Idempotency-Key": course_key},
        json=course_payload,
    )
    assert created.status_code == 201
    course = created.json()
    course_id = course["id"]

    replayed = await client.post(
        "/api/v1/courses",
        headers={**admin, "Idempotency-Key": course_key},
        json=course_payload,
    )
    assert replayed.status_code == 200
    assert replayed.json()["id"] == course_id

    reused_conflict = await client.post(
        "/api/v1/courses",
        headers={**admin, "Idempotency-Key": course_key},
        json={**course_payload, "title": "Другое название курса по Python"},
    )
    assert reused_conflict.status_code == 409
    assert reused_conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    # 3. Teacher can PATCH own course, cannot transfer ownership, other teacher gets 403
    patched = await client.patch(
        f"/api/v1/courses/{course_id}",
        headers=teacher,
        json={"title": "Backend-разработка на Python 3.12"},
    )
    assert patched.status_code == 200
    assert patched.json()["title"] == "Backend-разработка на Python 3.12"

    transfer = await client.patch(
        f"/api/v1/courses/{course_id}",
        headers=teacher,
        json={"professor_id": 2},
    )
    assert transfer.status_code == 403

    other_edit = await client.patch(
        f"/api/v1/courses/{course_id}",
        headers=other_teacher,
        json={"title": "Попытка чужого преподавателя"},
    )
    assert other_edit.status_code == 403

    # 4. Admin enrolls student (idempotent) and lists students
    enroll_key = str(uuid4())
    enrolled = await client.post(
        f"/api/v1/courses/{course_id}/students/10",
        headers={**admin, "Idempotency-Key": enroll_key},
    )
    assert enrolled.status_code == 201
    enrolled_replay = await client.post(
        f"/api/v1/courses/{course_id}/students/10",
        headers={**admin, "Idempotency-Key": enroll_key},
    )
    assert enrolled_replay.status_code == 200
    assert enrolled_replay.json()["enrolled_at"].rstrip("Z") == enrolled.json()[
        "enrolled_at"
    ].rstrip("Z")

    students_resp = await client.get(f"/api/v1/courses/{course_id}/students", headers=teacher)
    assert students_resp.status_code == 200
    assert students_resp.json()["student_ids"] == [10]

    # 5. Pagination and sorting
    courses_page = await client.get(
        "/api/v1/courses?offset=0&limit=10&sort=title:asc", headers=student
    )
    assert courses_page.status_code == 200
    assert courses_page.json()["pagination"] == {"offset": 0, "limit": 10, "total": 1}

    # 6. Teacher creates published assignment
    assignment_resp = await client.post(
        f"/api/v1/courses/{course_id}/assignments",
        headers={**teacher, "Idempotency-Key": str(uuid4())},
        json={
            "title": "Лабораторная работа №3",
            "description": "Реализуйте асинхронный REST API и middleware корреляции запросов.",
            "status": "PUBLISHED",
            "max_attempts": 3,
        },
    )
    assert assignment_resp.status_code == 201
    assignment_id = assignment_resp.json()["id"]

    # 7. Unenrolled student cannot submit
    outsider_sub = await client.post(
        "/api/v1/submissions",
        headers={**outsider, "Idempotency-Key": str(uuid4())},
        json={"assignment_id": assignment_id, "language": "python", "source_code": "print(1)"},
    )
    assert outsider_sub.status_code == 403

    # 8. Enrolled student submits up to 3 attempts; 4th is rejected with 409 ATTEMPTS_EXHAUSTED
    submission_ids: list[str] = []
    for attempt in range(1, 4):
        sub_resp = await client.post(
            "/api/v1/submissions",
            headers={**student, "Idempotency-Key": str(uuid4())},
            json={
                "assignment_id": assignment_id,
                "language": "python",
                "source_code": f"print({attempt})",
            },
        )
        assert sub_resp.status_code == 201
        body = sub_resp.json()
        assert body["attempt_number"] == attempt
        assert body["status"] == "SUBMITTED"
        submission_ids.append(body["id"])

    fourth = await client.post(
        "/api/v1/submissions",
        headers={**student, "Idempotency-Key": str(uuid4())},
        json={"assignment_id": assignment_id, "language": "python", "source_code": "print(4)"},
    )
    assert fourth.status_code == 409
    assert fourth.json()["code"] == "ATTEMPTS_EXHAUSTED"

    # 9. Student lists own submissions; outsider cannot see them
    my_subs = await client.get("/api/v1/submissions/me", headers=student)
    assert my_subs.status_code == 200
    assert my_subs.json()["pagination"]["total"] == 3

    hidden_sub = await client.get(f"/api/v1/submissions/{submission_ids[0]}", headers=outsider)
    assert hidden_sub.status_code == 404

    # 10. Teacher reviews submission (201 + idempotent replay 200 + duplicate conflict 409)
    review_key = str(uuid4())
    review_body = {"score": 95.0, "feedback": "Отличная архитектура и чистые тесты."}
    review_resp = await client.post(
        f"/api/v1/submissions/{submission_ids[0]}/review",
        headers={**teacher, "Idempotency-Key": review_key},
        json=review_body,
    )
    assert review_resp.status_code == 201
    assert review_resp.json()["score"] == 95.0

    review_replay = await client.post(
        f"/api/v1/submissions/{submission_ids[0]}/review",
        headers={**teacher, "Idempotency-Key": review_key},
        json=review_body,
    )
    assert review_replay.status_code == 200

    review_dup = await client.post(
        f"/api/v1/submissions/{submission_ids[0]}/review",
        headers={**teacher, "Idempotency-Key": str(uuid4())},
        json=review_body,
    )
    assert review_dup.status_code == 409
    assert review_dup.json()["code"] == "REVIEW_EXISTS"

    # 11. COMPLETED course remains visible (read-only) to enrolled student
    completed = await client.patch(
        f"/api/v1/courses/{course_id}", headers=admin, json={"status": "COMPLETED"}
    )
    assert completed.status_code == 200
    visible_completed = await client.get(f"/api/v1/courses/{course_id}", headers=student)
    assert visible_completed.status_code == 200
    assert visible_completed.json()["status"] == "COMPLETED"

    # 12. Admin deletes course
    deleted = await client.delete(f"/api/v1/courses/{course_id}", headers=admin)
    assert deleted.status_code == 204
