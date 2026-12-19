"""Minimal standards-compatible HS256 JWT validation and role dependencies."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from src.core.config import Settings

_bearer = HTTPBearer(auto_error=False)
_ROLE_ALIASES = {
    "admin": "admin",
    "teacher": "teacher",
    "professor": "teacher",
    "student": "student",
}


class TokenExpiredError(ValueError):
    """Raised when a syntactically valid, properly signed JWT has expired."""


@dataclass(frozen=True)
class Actor:
    user_id: int
    role: str


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def encode_access_token(
    *,
    user_id: int,
    role: str,
    secret: str,
    issuer: str = "course-service",
    audience: str = "course-services",
    expires_in: int = 3600,
) -> str:
    """Create a local token for demos and tests; production issuance is external."""
    header = {"alg": "HS256", "typ": "JWT"}
    now = int(time.time())
    payload = {
        "sub": str(user_id),
        "role": role,
        "iss": issuer,
        "aud": audience,
        "iat": now,
        "exp": now + expires_in,
    }
    first = base64.urlsafe_b64encode(json.dumps(header, separators=(",", ":")).encode()).rstrip(
        b"="
    )
    second = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).rstrip(
        b"="
    )
    signing_input = first + b"." + second
    signature = hmac.new(secret.encode(), signing_input, hashlib.sha256).digest()
    return (signing_input + b"." + base64.urlsafe_b64encode(signature).rstrip(b"=")).decode()


def _decode_access_token(token: str, settings: Settings) -> Actor:
    try:
        encoded_header, encoded_payload, encoded_signature = token.split(".")
        header = json.loads(_b64url_decode(encoded_header))
        payload = json.loads(_b64url_decode(encoded_payload))
        supplied = _b64url_decode(encoded_signature)
    except (ValueError, json.JSONDecodeError, TypeError) as error:
        raise ValueError("Malformed bearer token") from error

    if header.get("alg") != "HS256" or header.get("typ") != "JWT":
        raise ValueError("Unsupported JWT header")
    signing_input = f"{encoded_header}.{encoded_payload}".encode()
    expected = hmac.new(settings.jwt_secret.encode(), signing_input, hashlib.sha256).digest()
    if not hmac.compare_digest(supplied, expected):
        raise ValueError("Invalid bearer token signature")
    now = int(time.time())
    if int(payload.get("exp", 0)) <= now:
        raise TokenExpiredError("Bearer token has expired")
    if payload.get("iss") != settings.jwt_issuer:
        raise ValueError("Invalid bearer token issuer")
    audiences = payload.get("aud", [])
    if isinstance(audiences, str):
        audiences = [audiences]
    if settings.jwt_audience not in audiences:
        raise ValueError("Invalid bearer token audience")
    user_id = int(payload["sub"])
    raw_role = str(payload["role"]).lower()
    normalized_role = _ROLE_ALIASES.get(raw_role)
    if user_id < 0 or normalized_role is None:
        raise ValueError("Invalid bearer token claims")
    if normalized_role != "admin" and user_id == 0:
        raise ValueError("Non-admin user_id must be positive")
    return Actor(user_id=user_id, role=normalized_role)


async def current_actor(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Actor:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "TOKEN_MISSING", "message": "Bearer token is required"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    settings: Settings = request.app.state.settings
    try:
        return _decode_access_token(credentials.credentials, settings)
    except TokenExpiredError as error:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "TOKEN_EXPIRED", "message": str(error)},
            headers={"WWW-Authenticate": "Bearer"},
        ) from error
    except (ValueError, KeyError) as error:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "TOKEN_INVALID", "message": str(error)},
            headers={"WWW-Authenticate": "Bearer"},
        ) from error


def require_roles(
    *roles: str,
) -> Callable[..., Coroutine[Any, Any, Actor]]:
    allowed = {_ROLE_ALIASES.get(role.lower(), role.lower()) for role in roles}

    async def dependency(actor: Annotated[Actor, Depends(current_actor)]) -> Actor:
        if actor.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "FORBIDDEN", "message": "This role cannot perform the operation"},
            )
        return actor

    return dependency
