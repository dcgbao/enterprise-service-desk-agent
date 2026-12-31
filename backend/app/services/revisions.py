"""Versioned requester edits and replacement approvals."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import Approval, Revision, Ticket, TicketEvent
from app.services.approvals import resolve_support_assignee
from app.services.authorization import (
    Conflict,
    Inaccessible,
    requester_tickets,
    require_revision,
)
from app.services.intake import (
    Category,
    InvalidInput,
    _lock_active_requester,
    _lock_eligible_approver,
    validate_request_details,
)
from app.services.priority import calculate_priority
from app.services.receipts import (
    compute_input_digest,
    find_receipt,
    is_receipt_conflict,
    record_receipt,
    require_matching_digest,
    user_principal,
)

OPERATION = "ticket.revise"
EDITABLE = {
    Category.EQUIPMENT: ("item_id", "quantity", "justification"),
    Category.ACCESS: ("app_id", "level", "justification"),
}


def current_approval(db, ticket):
    return db.scalar(
        select(Approval)
        .where(Approval.ticket_id == ticket.id, Approval.invalidated_at.is_(None))
        .with_for_update()
    )


def event(ticket, actor_id, correlation_id, now, action, previous, note, *, rev=None, **details):
    return TicketEvent(
        ticket_id=ticket.id,
        rev=ticket.current_rev if rev is None else rev,
        actor_id=actor_id,
        action=action,
        from_status=previous,
        to_status=ticket.status,
        public_note=note,
        audit_details=details,
        correlation_id=correlation_id,
        occurred_at=now,
    )


def open_approval(
    db, ticket, approver_id, actor_id, correlation_id, now, previous, *, reroute=False
):
    """Open a fresh approval on the current revision. Caller holds the ticket lock."""
    old = current_approval(db, ticket)
    if old is not None:
        old.invalidated_at = now
        db.add(
            event(
                ticket,
                actor_id,
                correlation_id,
                now,
                "invalidated",
                previous,
                "Previous approval invalidated",
                rev=old.rev,
                approval_id=str(old.id),
            )
        )
        db.flush()
    ticket.status, ticket.support_id = "Pending approval", None
    approval = Approval(
        ticket_id=ticket.id, rev=ticket.current_rev, approver_id=approver_id, decision="pending"
    )
    db.add(approval)
    db.flush()
    if reroute:
        db.add(
            event(
                ticket,
                actor_id,
                correlation_id,
                now + timedelta(microseconds=1),
                "rerouted",
                previous,
                "Fresh approval required",
                approval_id=str(approval.id),
            )
        )
    db.add(
        event(
            ticket,
            None,
            correlation_id,
            now + timedelta(microseconds=3),
            "approval_requested",
            "Pending approval",
            "Routed for approval",
            approval_id=str(approval.id),
        )
    )
    return approval.id


def _owned(db, actor, ticket_id):
    ticket = db.scalar(requester_tickets(actor).where(Ticket.id == ticket_id).with_for_update())
    if ticket is None:
        raise Inaccessible
    return ticket


def _replay(db, ticket, principal, key, digest):
    receipt = find_receipt(db, principal, OPERATION, key)
    if receipt:
        require_matching_digest(receipt, digest)
        if receipt.resource_id != ticket.id:
            raise Conflict
        return receipt.response_snapshot
    return None


def revise_ticket(
    engine,
    actor,
    ticket_id: UUID,
    revision: int,
    version: int,
    changes: dict,
    key: str,
    correlation_id: UUID,
):
    principal = user_principal(actor.user_id)
    digest = compute_input_digest(
        OPERATION,
        {
            "ticket_id": str(ticket_id),
            "revision": revision,
            "ticket_version": version,
            "changes": {k: str(v) if isinstance(v, UUID) else v for k, v in changes.items()},
        },
    )
    try:
        with Session(engine) as db, db.begin():
            db.connection().exec_driver_sql("SET LOCAL statement_timeout = 3000")
            ticket = _owned(db, actor, ticket_id)
            # Match the lock order of approval and fulfillment commands.
            current_approval(db, ticket)
            requester = _lock_active_requester(db, actor)
            if saved := _replay(db, ticket, principal, key, digest):
                return saved
            require_revision(actor, ticket, revision, version)
            keys = EDITABLE[ticket.category]
            if not changes or any(k not in keys or v is None for k, v in changes.items()):
                raise InvalidInput("Supply valid material fields for the ticket category")
            original = db.get(Revision, (ticket.id, ticket.current_rev))
            previous_fields = {k: getattr(original, k) for k in keys}
            fields, route = validate_request_details(
                db, requester, Category(ticket.category), {**previous_fields, **changes}
            )
            if fields == previous_fields:
                raise Conflict
            label = "Direct Manager" if ticket.category == "equipment" else "Application Owner"
            try:
                approver = _lock_eligible_approver(db, route, ticket.requester_id, label)
            except InvalidInput:
                approver = None
            now = datetime.now(UTC)
            previous = ticket.status
            ticket.current_rev += 1
            ticket.version += 1
            ticket.updated_at = now
            priority = calculate_priority(
                original.reported_impact,
                original.reported_urgency,
                original.priority_evidence,
                created_at=ticket.created_at,
            )
            db.add(
                Revision(
                    ticket_id=ticket.id,
                    rev=ticket.current_rev,
                    category=ticket.category,
                    author_id=actor.user_id,
                    created_at=now,
                    reported_impact=priority.reported_impact,
                    reported_urgency=priority.reported_urgency,
                    priority_evidence=priority.priority_evidence,
                    priority=priority.priority,
                    policy_version=priority.policy_version,
                    response_due_at=priority.response_due_at,
                    disposition_due_at=priority.disposition_due_at,
                    **fields,
                )
            )
            db.flush()
            if approver is not None:
                approval_id = open_approval(
                    db, ticket, approver, actor.user_id, correlation_id, now, previous
                )
            else:
                support, changed = resolve_support_assignee(db, ticket)
                if support is None:
                    raise InvalidInput(
                        "No eligible approval authority or Support User is available"
                    )
                approval_id = None
                old = current_approval(db, ticket)
                if old is not None:
                    old.invalidated_at = now
                    db.add(
                        event(
                            ticket,
                            actor.user_id,
                            correlation_id,
                            now,
                            "invalidated",
                            previous,
                            "Previous approval invalidated",
                            rev=old.rev,
                            approval_id=str(old.id),
                        )
                    )
                ticket.status, ticket.support_id = "Needs attention", support
                db.add(
                    event(
                        ticket,
                        None,
                        correlation_id,
                        now + timedelta(microseconds=2),
                        "needs_attention",
                        previous,
                        "Approval routing requires IT Support review",
                        reason="routing_blocked",
                    )
                )
                if changed:
                    db.add(
                        event(
                            ticket,
                            None,
                            correlation_id,
                            now + timedelta(microseconds=3),
                            "assigned",
                            ticket.status,
                            "Assigned to IT Support",
                            support_id=str(support),
                        )
                    )
            db.add(
                event(
                    ticket,
                    actor.user_id,
                    correlation_id,
                    now + timedelta(microseconds=1),
                    "revised",
                    previous,
                    "Request details updated",
                    previous_revision=revision,
                )
            )
            result = {
                "ticket_id": str(ticket.id),
                "approval_id": str(approval_id) if approval_id else None,
                "revision": ticket.current_rev,
                "ticket_version": ticket.version,
                "result_code": "revised" if approval_id else "needs_attention",
            }
            record_receipt(
                db,
                principal_key=principal,
                operation=OPERATION,
                idempotency_key=key,
                input_digest=digest,
                resource_id=ticket.id,
                http_status=200,
                response_snapshot=result,
            )
            return result
    except IntegrityError as exc:
        if not is_receipt_conflict(exc):
            raise
        with Session(engine) as db, db.begin():
            db.connection().exec_driver_sql("SET LOCAL statement_timeout = 3000")
            ticket = _owned(db, actor, ticket_id)
            _lock_active_requester(db, actor)
            if saved := _replay(db, ticket, principal, key, digest):
                return saved
        raise Conflict from None
