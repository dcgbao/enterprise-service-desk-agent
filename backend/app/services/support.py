"""Assigned Support User actions for escalated software support tickets."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ai.contracts import valid_text
from app.db.models import TicketEvent
from app.services.authorization import Actor, Conflict, Inaccessible, Role, require_support_action
from app.services.fulfillment import (
    SUPPORT_ACTION_OPERATION,
    SupportActionResult,
    _lock_support_ticket,
    _replay_support_receipt,
)
from app.services.intake import InvalidInput
from app.services.receipts import (
    compute_input_digest,
    find_receipt,
    is_receipt_conflict,
    record_receipt,
    user_principal,
    validate_idempotency_key,
)

SOFTWARE_SUPPORT_ACTIONS = frozenset({"start", "record_work", "resolve"})
MAX_WORK_NOTE_LENGTH = 2000


def _normalize_note(action: str, note: str | None) -> str | None:
    if note is None:
        if action in {"record_work", "resolve"}:
            raise InvalidInput(f"A nonblank note is required for {action}")
        return None
    if not isinstance(note, str) or "\x00" in note:
        raise InvalidInput("Support note must be valid text")
    cleaned = note.strip()
    if not cleaned:
        if action in {"record_work", "resolve"}:
            raise InvalidInput(f"A nonblank note is required for {action}")
        return None
    if not valid_text(cleaned, MAX_WORK_NOTE_LENGTH):
        raise InvalidInput(f"Support note must be at most {MAX_WORK_NOTE_LENGTH} characters")
    return cleaned


def _execute_software_tx(
    db: Session,
    actor: Actor,
    *,
    principal_key: str,
    ticket_id: UUID,
    action: str,
    revision: int,
    ticket_version: int,
    note: str | None,
    idempotency_key: str,
    input_digest: str,
    correlation_id: UUID,
) -> SupportActionResult:
    ticket = _lock_support_ticket(db, actor, ticket_id)

    existing_receipt = find_receipt(db, principal_key, SUPPORT_ACTION_OPERATION, idempotency_key)
    if existing_receipt is not None:
        return _replay_support_receipt(ticket.id, existing_receipt, input_digest)

    if ticket.category != "software":
        raise Conflict

    require_support_action(actor, ticket, action, revision, ticket_version)

    now = datetime.now(UTC)
    previous_status = ticket.status

    if action == "start":
        ticket.status = "In progress"
        ticket.version += 1
        ticket.updated_at = now
        event_action = "started"
        public_note = note or "Support investigation started"
        result_code = "in_progress"
    elif action == "record_work":
        ticket.version += 1
        ticket.updated_at = now
        event_action = "work_recorded"
        public_note = note
        result_code = "work_recorded"
    else:
        ticket.status = "Resolved"
        ticket.version += 1
        ticket.updated_at = now
        event_action = "resolved"
        public_note = note
        result_code = "resolved"

    db.add(
        TicketEvent(
            ticket_id=ticket.id,
            rev=ticket.current_rev,
            actor_id=actor.user_id,
            action=event_action,
            from_status=previous_status,
            to_status=ticket.status,
            public_note=public_note,
            audit_details={
                "support_id": str(actor.user_id),
                "action": action,
                "outcome": result_code,
            },
            correlation_id=correlation_id,
            occurred_at=now,
        )
    )

    snapshot = {
        "ticket_id": str(ticket.id),
        "approval_id": None,
        "revision": ticket.current_rev,
        "ticket_version": ticket.version,
        "result_code": result_code,
    }
    record_receipt(
        db,
        principal_key=principal_key,
        operation=SUPPORT_ACTION_OPERATION,
        idempotency_key=idempotency_key,
        input_digest=input_digest,
        resource_id=ticket.id,
        http_status=200,
        response_snapshot=snapshot,
    )
    return SupportActionResult(http_status=200, snapshot=snapshot, replayed=False)


def execute_software_support_action(
    engine: Engine,
    actor: Actor,
    *,
    ticket_id: UUID,
    action: str,
    revision: int,
    ticket_version: int,
    idempotency_key: str,
    note: str | None = None,
    correlation_id: UUID | None = None,
) -> SupportActionResult:
    """Execute an assigned Support User's software ticket action (start, record_work, resolve)."""
    if action not in SOFTWARE_SUPPORT_ACTIONS:
        raise InvalidInput("Unsupported software support action")
    if type(revision) is not int or revision < 1:
        raise InvalidInput("Revision must be a positive integer")
    if type(ticket_version) is not int or ticket_version < 1:
        raise InvalidInput("Ticket version must be a positive integer")
    cleaned_note = _normalize_note(action, note)
    try:
        validated_key = validate_idempotency_key(idempotency_key)
    except ValueError as exc:
        raise InvalidInput(str(exc)) from None
    if Role.SUPPORT not in actor.roles:
        raise Inaccessible

    principal_key = user_principal(actor.user_id)
    input_digest = compute_input_digest(
        SUPPORT_ACTION_OPERATION,
        {
            "ticket_id": str(ticket_id),
            "action": action,
            "revision": revision,
            "ticket_version": ticket_version,
            "note": cleaned_note,
        },
    )
    corr_id = correlation_id or uuid4()

    try:
        with Session(engine) as db, db.begin():
            return _execute_software_tx(
                db,
                actor,
                principal_key=principal_key,
                ticket_id=ticket_id,
                action=action,
                revision=revision,
                ticket_version=ticket_version,
                note=cleaned_note,
                idempotency_key=validated_key,
                input_digest=input_digest,
                correlation_id=corr_id,
            )
    except IntegrityError as exc:
        if is_receipt_conflict(exc):
            with Session(engine) as db, db.begin():
                _lock_support_ticket(db, actor, ticket_id)
                winning = find_receipt(db, principal_key, SUPPORT_ACTION_OPERATION, validated_key)
                if winning is None:
                    raise Conflict from None
                return _replay_support_receipt(ticket_id, winning, input_digest)
        raise
