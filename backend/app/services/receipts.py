"""Idempotency key validation, canonical input digests, and command receipt persistence."""

import json
from hashlib import sha256
from typing import Any
from uuid import UUID

import psycopg
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import CommandReceipt
from app.services.authorization import Conflict

SYSTEM_PRINCIPAL = "system"
MAX_IDEMPOTENCY_KEY_LENGTH = 128

ALLOWED_SNAPSHOT_KEYS = frozenset(
    {
        "resource_id",
        "conversation_id",
        "turn_id",
        "message_id",
        "ticket_id",
        "approval_id",
        "revision",
        "rev",
        "version",
        "draft_version",
        "ticket_version",
        "result_code",
    }
)


def user_principal(user_id: UUID) -> str:
    return str(user_id)


def validate_idempotency_key(key: str | None) -> str:
    if (
        not isinstance(key, str)
        or not 1 <= len(key) <= MAX_IDEMPOTENCY_KEY_LENGTH
        or not all(33 <= ord(ch) <= 126 for ch in key)
    ):
        raise ValueError("Invalid Idempotency-Key")
    return key


def compute_input_digest(operation: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"operation": operation, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return sha256(canonical.encode("utf-8")).hexdigest()


def validate_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(snapshot, dict):
        raise ValueError("Response snapshot must be a JSON object")
    disallowed = set(snapshot) - ALLOWED_SNAPSHOT_KEYS
    if disallowed:
        raise ValueError("Response snapshot contains disallowed keys")
    for value in snapshot.values():
        if value is not None and not isinstance(value, (bool, int, float, str)):
            raise ValueError("Response snapshot values must be JSON scalars")
    return dict(snapshot)


def find_receipt(
    db: Session, principal_key: str, operation: str, idempotency_key: str
) -> CommandReceipt | None:
    return db.get(CommandReceipt, (principal_key, operation, idempotency_key))


def require_matching_digest(receipt: CommandReceipt, expected_digest: str) -> None:
    if receipt.input_digest != expected_digest:
        raise Conflict


def record_receipt(
    db: Session,
    *,
    principal_key: str,
    operation: str,
    idempotency_key: str,
    input_digest: str,
    resource_id: UUID,
    http_status: int,
    response_snapshot: dict[str, Any],
) -> CommandReceipt:
    if not 100 <= http_status <= 599:
        raise ValueError("Invalid HTTP status for command receipt")
    validated = validate_snapshot(response_snapshot)
    receipt = CommandReceipt(
        principal_key=principal_key,
        operation=operation,
        idempotency_key=idempotency_key,
        input_digest=input_digest,
        resource_id=resource_id,
        http_status=http_status,
        response_snapshot=validated,
    )
    db.add(receipt)
    db.flush()
    return receipt


def is_unique_violation(exc: IntegrityError, constraint_name: str) -> bool:
    orig = exc.orig
    return (
        isinstance(orig, psycopg.errors.UniqueViolation)
        and getattr(orig.diag, "constraint_name", None) == constraint_name
    )


def is_receipt_conflict(exc: IntegrityError) -> bool:
    return is_unique_violation(exc, "command_receipts_pkey")
