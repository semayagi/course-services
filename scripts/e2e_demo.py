"""End-to-end verification script against a live docker-compose course-service stack.

Usage:
    docker compose up -d --build
    cd course-service && uv run python ../scripts/e2e_demo.py
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx2 as httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "course-service"))
from src.web.auth import encode_access_token

BASE_URL = os.getenv("E2E_BASE_URL", "http://127.0.0.1:8000")
JWT_SECRET = os.getenv("JWT_SECRET", "compose-dev-jwt-secret-change-me")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "compose-dev-webhook-secret-change-me")


def _auth(user_id: int, role: str) -> dict[str, str]:
    token = encode_access_token(user_id=user_id, role=role, secret=JWT_SECRET)
    return {"Authorization": f"Bearer {token}"}


def main() -> int:
    admin = _auth(0, "admin")
    teacher = _auth(1, "professor")
    student = _auth(10, "student")

    with httpx.Client(base_url=BASE_URL, timeout=10.0) as client:
        # 1. Health check (Postgres + Redis), with brief startup wait
        health: httpx.Response | None = None
        for _ in range(20):
            try:
                health = client.get("/service/")
                if health.status_code == 200:
                    break
            except httpx.RequestError:
                pass
            time.sleep(0.5)
        assert health is not None and health.status_code == 200, "Service did not become healthy"
        h_json = health.json()
        print("1. Health:", h_json)
        assert h_json["healthy"] is True
        assert h_json["database"] == "ok"
        assert h_json["cache"] == "redis_ok"

        # 2. Unauthorized check
        unauth = client.get("/api/v1/courses")
        assert unauth.status_code == 401
        print("2. Auth guard 401:", unauth.json()["code"])

        # 3. Create course + idempotent replay
        idem = str(uuid4())
        payload = {
            "title": "E2E Docker Compose Python Course",
            "description": (
                "Сквозная проверка работы course-service в Docker Compose с PostgreSQL 16, "
                "Redis 7, Cache-Aside, Rate Limiting и Celery."
            ),
            "professor_id": 1,
            "status": "PUBLISHED",
        }
        c1 = client.post("/api/v1/courses", headers={**admin, "Idempotency-Key": idem}, json=payload)
        assert c1.status_code == 201, c1.text
        c2 = client.post("/api/v1/courses", headers={**admin, "Idempotency-Key": idem}, json=payload)
        assert c2.status_code == 200, c2.text
        course_id = c1.json()["id"]
        print(
            f"3. Course created ({c1.status_code}) & replayed ({c2.status_code}): id={course_id}, "
            f"X-RateLimit-Remaining={c2.headers.get('X-RateLimit-Remaining')}"
        )

        # 4. Cache-Aside: MISS -> HIT -> PATCH invalidation -> MISS
        g1 = client.get(f"/api/v1/courses/{course_id}", headers=admin)
        g2 = client.get(f"/api/v1/courses/{course_id}", headers=admin)
        assert g1.headers["X-Cache"] == "MISS"
        assert g2.headers["X-Cache"] == "HIT"
        client.patch(
            f"/api/v1/courses/{course_id}",
            headers=teacher,
            json={"title": "E2E Updated Course Title (Cache Invalidated)"},
        )
        g3 = client.get(f"/api/v1/courses/{course_id}", headers=admin)
        assert g3.headers["X-Cache"] == "MISS"
        assert g3.json()["title"] == "E2E Updated Course Title (Cache Invalidated)"
        print(
            f"4. Cache-Aside Redis: GET1={g1.headers['X-Cache']} -> GET2={g2.headers['X-Cache']} "
            f"-> PATCH -> GET3={g3.headers['X-Cache']}"
        )

        # 5. Enroll student, create assignment, submit solution
        en = client.post(
            f"/api/v1/courses/{course_id}/students/10",
            headers={**admin, "Idempotency-Key": str(uuid4())},
        )
        assert en.status_code in (200, 201), en.text

        asg = client.post(
            f"/api/v1/courses/{course_id}/assignments",
            headers={**teacher, "Idempotency-Key": str(uuid4())},
            json={
                "title": "E2E Assignment",
                "description": "Проверка полного цикла сдачи решения, вебхука и выставления оценки.",
                "status": "PUBLISHED",
                "max_attempts": 3,
            },
        )
        assert asg.status_code == 201, asg.text
        assignment_id = asg.json()["id"]

        sub = client.post(
            "/api/v1/submissions",
            headers={**student, "Idempotency-Key": str(uuid4())},
            json={
                "assignment_id": assignment_id,
                "language": "python",
                "source_code": "print('hello e2e')",
            },
        )
        assert sub.status_code == 201, sub.text
        submission_id = sub.json()["id"]
        print(f"5. Enrolled, created assignment & submission: id={submission_id}")

        # 6. Signed HMAC-SHA256 webhook + duplicate protection
        event = {
            "event_id": f"e2e-evt-{uuid4()}",
            "submission_id": submission_id,
            "status": "COMPLETED",
            "job_id": "e2e-job-1",
            "result": {"similarity": 0.03, "passed": True},
        }
        ts = str(int(time.time()))
        raw = json.dumps(event, separators=(",", ":")).encode("utf-8")
        sig = hmac.new(WEBHOOK_SECRET.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
        wh_headers = {
            "Content-Type": "application/json",
            "X-Webhook-Timestamp": ts,
            "X-Webhook-Signature": f"sha256={sig}",
        }
        w1 = client.post("/api/v1/webhooks/plagiarism", content=raw, headers=wh_headers)
        w2 = client.post("/api/v1/webhooks/plagiarism", content=raw, headers=wh_headers)
        assert w1.status_code == 202 and w1.json() == {"accepted": True, "duplicate": False}
        assert w2.status_code == 202 and w2.json() == {"accepted": True, "duplicate": True}
        print("6. HMAC Webhook accepted & duplicate deduplicated:", w1.json(), w2.json())

        # 7. Teacher review + cleanup course
        rev = client.post(
            f"/api/v1/submissions/{submission_id}/review",
            headers={**teacher, "Idempotency-Key": str(uuid4())},
            json={"score": 100.0, "feedback": "E2E passed cleanly!"},
        )
        assert rev.status_code == 201, rev.text
        deleted = client.delete(f"/api/v1/courses/{course_id}", headers=admin)
        assert deleted.status_code == 204
        print("7. Review created (score=100.0) & test course cleaned up. ALL E2E CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
