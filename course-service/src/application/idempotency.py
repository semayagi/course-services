"""Request fingerprints and validation for durable Idempotency-Key replay."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from src.domain.errors import ConflictError
from src.infrastructure.db.models import IdempotencyRecord
from src.web.auth import Actor


def _normalize(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    return value


def fingerprint(payload: Any) -> str:
    normalized = _normalize(payload)
    serialized = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def validate_replay(
    record: IdempotencyRecord, actor: Actor, operation: str, payload_hash: str
) -> None:
    if record.actor_id != actor.user_id or record.operation != operation:
        raise ConflictError(
            "Idempotency key was already used for a different operation",
            code="IDEMPOTENCY_KEY_REUSED",
        )
    if record.request_hash != payload_hash:
        raise ConflictError(
            "Idempotency key was reused with a different request body",
            code="IDEMPOTENCY_KEY_REUSED",
        )


def make_record(
    key: str,
    actor: Actor,
    operation: str,
    payload_hash: str,
    resource_type: str,
    resource_id: str,
) -> IdempotencyRecord:
    return IdempotencyRecord(
        key=key,
        actor_id=actor.user_id,
        operation=operation,
        request_hash=payload_hash,
        resource_type=resource_type,
        resource_id=resource_id,
    )
