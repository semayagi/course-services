"""Generate fresh HS256 JWT tokens (admin, teacher, student) for Swagger / local demo."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from pathlib import Path


def _load_dotenv(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _b64url(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def make_token(
    *,
    user_id: int,
    role: str,
    secret: str,
    issuer: str,
    audience: str,
    expires_in: int = 14400,
) -> str:
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": str(user_id),
        "role": role,
        "iss": issuer,
        "aud": audience,
        "iat": now,
        "exp": now + expires_in,
    }
    first = _b64url(json.dumps(header, separators=(",", ":")).encode())
    second = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = first + b"." + second
    signature = hmac.new(secret.encode(), signing_input, hashlib.sha256).digest()
    return (signing_input + b"." + _b64url(signature)).decode()


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    dotenv = _load_dotenv(root / ".env")
    secret = os.getenv("JWT_SECRET") or dotenv.get("JWT_SECRET", "compose-dev-jwt-secret-change-me")
    issuer = os.getenv("JWT_ISSUER") or dotenv.get("JWT_ISSUER", "course-service")
    audience = os.getenv("JWT_AUDIENCE") or dotenv.get("JWT_AUDIENCE", "course-services")

    for role, user_id in (("admin", 0), ("teacher", 1), ("student", 10)):
        token = make_token(
            user_id=user_id,
            role=role,
            secret=secret,
            issuer=issuer,
            audience=audience,
        )
        print(f"=== {role.upper()} (user_id={user_id}) ===")
        print(token)
        print()


if __name__ == "__main__":
    main()
