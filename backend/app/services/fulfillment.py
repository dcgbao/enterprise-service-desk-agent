"""Assigned Support User equipment fulfillment actions with BR-04 revalidation."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    Approval,
    CommandReceipt,
    EquipmentItem,
    Revision,
    Ticket,
    TicketEvent,
    User,
    UserRole,
)
from app.services.approvals import resolve_support_assignee
from app.services.authorization import (
    Actor,
    Conflict,
    Inaccessible,
    Role,
    require_support_action,
)
from app.services.intake import InvalidInput
from app.services.inventory import allocate_equipment
from app.services.receipts import (
    compute_input_digest,
    find_receipt,
    is_receipt_conflict,
    record_receipt,
    require_matching_digest,
    user_principal,
    validate_idempotency_key,
)

SUPPORT_ACTION_OPERATION = "ticket.support_action"
EQUIPMENT_FULFILLMENT_ACTIONS = frozenset({"start", "complete"})

_ALLOCATION_FAILURE_NOTES: dict[str, tuple[str, str]] = {
    "insufficient_inventory": (
        "Insufficient equipment inventory",
        "Insufficient inventory to allocate the full requested quantity",
    ),
    "existing_allocation_conflict": (
        "Existing equipment allocation detected",
        "Fulfillment paused for IT Support reconciliation of existing allocations",
    ),
    "invalid_revision": (
        "Equipment request validation failed",
        "Fulfillment blocked by invalid equipment request details",
    ),
}
_DEFAULT_ALLOCATION_FAILURE_NOTES = (
    "Equipment allocation could not be completed",
    "Equipment fulfillment failed and requires IT Support review",
)


@dataclass(frozen=True)
class SupportActionResult:
    http_status: int
    snapshot: dict[str, Any]
    replayed: bool


def _lock_support_ticket(db: Session, actor: Actor, ticket_id: UUID) -> Ticket:
    ticket = db.scalar(
        select(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.support_id == actor.user_id,
            Ticket.requester_id != actor.user_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if ticket is None:
        raise Inaccessible
    eligible = db.scalar(
        select(User.id)
        .join(UserRole, UserRole.user_id == User.id)
        .where(User.id == actor.user_id, User.active, UserRole.role == Role.SUPPORT)
        .with_for_update(read=True)
    )
    if eligible is None:
        raise Inaccessible
    return ticket


def _replay_support_receipt(
    ticket_id: UUID, receipt: CommandReceipt, expected_digest: str
) -> SupportActionResult:
    require_matching_digest(receipt, expected_digest)
    snapshot = dict(receipt.response_snapshot)
    if receipt.resource_id != ticket_id or snapshot.get("ticket_id") != str(ticket_id):
        raise Conflict
    return SupportActionResult(http_status=receipt.http_status, snapshot=snapshot, replayed=True)


def _lock_eligible_direct_manager(db: Session, requester: User | None) -> UUID | None:
    if requester is None or not requester.active or requester.manager_id is None:
        return None
    if requester.manager_id == requester.id:
        return None
    return db.scalar(
        select(User.id)
        .join(UserRole, UserRole.user_id == User.id)
        .where(
            User.id == requester.manager_id,
            User.active,
            UserRole.role == Role.APPROVER,
        )
        .with_for_update(read=True)
    )


def _revalidate_equipment_approval(
    db: Session, ticket: Ticket, revision: Revision
) -> tuple[Approval | None, str | None, UUID | None]:
    """Revalidate BR-04 rules under lock before starting or completing equipment fulfillment.

    Returns (current_approval, failure_reason, eligible_replacement_manager_id).
    """
    current_approval = db.scalar(
        select(Approval)
        .where(Approval.ticket_id == ticket.id, Approval.invalidated_at.is_(None))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    requester = db.scalar(
        select(User).where(User.id == ticket.requester_id).with_for_update(read=True)
    )
    item = db.scalar(
        select(EquipmentItem)
        .where(EquipmentItem.id == revision.item_id)
        .with_for_update(read=True)
    )

    if (
        item is None
        or not item.active
        or revision.quantity is None
        or not 1 <= revision.quantity <= 5
        or not revision.justification
        or not revision.justification.strip()
    ):
        return current_approval, "validation_blocked", None

    if requester is None or not requester.active:
        return current_approval, "requester_inactive", None

    current_manager_id = _lock_eligible_direct_manager(db, requester)

    if (
        current_approval is None
        or current_approval.rev != ticket.current_rev
        or current_approval.decision != "approved"
        or current_approval.approver_id == ticket.requester_id
    ):
        return current_approval, "approval_stale", current_manager_id

    if current_manager_id is None or current_approval.approver_id != current_manager_id:
        return current_approval, "authority_changed", current_manager_id

    return current_approval, None, current_manager_id


def _handle_revalidation_failure(
    db: Session,
    *,
    actor: Actor,
    ticket: Ticket,
    action: str,
    current_approval: Approval | None,
    failure_reason: str,
    replacement_manager_id: UUID | None,
    principal_key: str,
    idempotency_key: str,
    input_digest: str,
    correlation_id: UUID,
) -> SupportActionResult:
    now = datetime.now(UTC)
    previous_status = ticket.status
    events: list[TicketEvent] = []
    offset = 0

    reapproval_eligible = (
        action == "start"
        and previous_status == "Approved"
        and ticket.fulfillment_started_at is None
        and failure_reason in {"approval_stale", "authority_changed"}
        and replacement_manager_id is not None
    )

    support_id: UUID | None = None
    support_changed = False
    if not reapproval_eligible:
        support_id, support_changed = resolve_support_assignee(db, ticket)
        if support_id is None:
            raise InvalidInput("Support assignment blocked: no eligible Support User available")

    if failure_reason in {"approval_stale", "authority_changed"} and current_approval is not None:
        current_approval.invalidated_at = now
        db.flush()
        events.append(
            TicketEvent(
                ticket_id=ticket.id,
                rev=ticket.current_rev,
                actor_id=None,
                action="invalidated",
                from_status=previous_status,
                to_status=previous_status,
                public_note="Approval invalidated during pre-fulfillment revalidation",
                audit_details={
                    "approval_id": str(current_approval.id),
                    "reason": failure_reason,
                    "outcome": "invalidated",
                },
                correlation_id=correlation_id,
                occurred_at=now,
            )
        )
        offset += 1

    # Before execution starts, an eligible replacement authority returns the ticket to Pending approval
    # and clears the obsolete support assignment until fresh approval completes.
    if reapproval_eligible:
        assert replacement_manager_id is not None
        replacement = Approval(
            ticket_id=ticket.id,
            rev=ticket.current_rev,
            approver_id=replacement_manager_id,
            decision="pending",
        )
        db.add(replacement)
        db.flush()
        ticket.status = "Pending approval"
        ticket.support_id = None
        ticket.version += 1
        ticket.updated_at = now
        events.append(
            TicketEvent(
                ticket_id=ticket.id,
                rev=ticket.current_rev,
                actor_id=None,
                action="rerouted",
                from_status=previous_status,
                to_status="Pending approval",
                public_note="Fresh approval required from current Direct Manager",
                audit_details={
                    "previous_approval_id": (
                        str(current_approval.id) if current_approval is not None else None
                    ),
                    "new_approval_id": str(replacement.id),
                    "approver_id": str(replacement_manager_id),
                    "reason": failure_reason,
                    "outcome": "rerouted",
                },
                correlation_id=correlation_id,
                occurred_at=now + timedelta(microseconds=offset),
            )
        )
        events.append(
            TicketEvent(
                ticket_id=ticket.id,
                rev=ticket.current_rev,
                actor_id=None,
                action="approval_requested",
                from_status="Pending approval",
                to_status="Pending approval",
                public_note="Routed for approval",
                audit_details={
                    "approval_id": str(replacement.id),
                    "approver_id": str(replacement_manager_id),
                    "routing_basis": "direct_manager",
                    "outcome": "pending",
                },
                correlation_id=correlation_id,
                occurred_at=now + timedelta(microseconds=offset + 1),
            )
        )
        db.add_all(events)
        snapshot = {
            "ticket_id": str(ticket.id),
            "approval_id": str(replacement.id),
            "revision": ticket.current_rev,
            "ticket_version": ticket.version,
            "result_code": "reapproval_required",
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

    assert support_id is not None
    ticket.status = "Needs attention"
    ticket.support_id = support_id
    ticket.version += 1
    ticket.updated_at = now
    events.append(
        TicketEvent(
            ticket_id=ticket.id,
            rev=ticket.current_rev,
            actor_id=actor.user_id,
            action="needs_attention",
            from_status=previous_status,
            to_status="Needs attention",
            public_note="Fulfillment withheld after revalidation failure",
            audit_details={
                "action": action,
                "reason": failure_reason,
                "support_id": str(support_id),
                "outcome": "needs_attention",
            },
            correlation_id=correlation_id,
            occurred_at=now + timedelta(microseconds=offset),
        )
    )
    if support_changed:
        events.append(
            TicketEvent(
                ticket_id=ticket.id,
                rev=ticket.current_rev,
                actor_id=None,
                action="assigned",
                from_status="Needs attention",
                to_status="Needs attention",
                public_note="Assigned to IT Support",
                audit_details={
                    "support_id": str(support_id),
                    "outcome": "assigned",
                },
                correlation_id=correlation_id,
                occurred_at=now + timedelta(microseconds=offset + 1),
            )
        )
    db.add_all(events)
    snapshot = {
        "ticket_id": str(ticket.id),
        "approval_id": (
            str(current_approval.id)
            if current_approval is not None and current_approval.invalidated_at is None
            else None
        ),
        "revision": ticket.current_rev,
        "ticket_version": ticket.version,
        "result_code": "needs_attention",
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


def _execute_equipment_action_tx(
    db: Session,
    actor: Actor,
    *,
    principal_key: str,
    ticket_id: UUID,
    action: str,
    revision_num: int,
    ticket_version: int,
    idempotency_key: str,
    input_digest: str,
    correlation_id: UUID,
) -> SupportActionResult:
    ticket = _lock_support_ticket(db, actor, ticket_id)

    existing_receipt = find_receipt(db, principal_key, SUPPORT_ACTION_OPERATION, idempotency_key)
    if existing_receipt is not None:
        return _replay_support_receipt(ticket.id, existing_receipt, input_digest)

    if ticket.category != "equipment":
        raise Conflict
    require_support_action(actor, ticket, action, revision_num, ticket_version)

    revision = db.get(Revision, (ticket.id, ticket.current_rev))
    if revision is None:
        raise RuntimeError("Missing current revision for ticket")

    current_approval, failure_reason, replacement_manager_id = _revalidate_equipment_approval(
        db, ticket, revision
    )
    if failure_reason is not None:
        return _handle_revalidation_failure(
            db,
            actor=actor,
            ticket=ticket,
            action=action,
            current_approval=current_approval,
            failure_reason=failure_reason,
            replacement_manager_id=replacement_manager_id,
            principal_key=principal_key,
            idempotency_key=idempotency_key,
            input_digest=input_digest,
            correlation_id=correlation_id,
        )

    assert current_approval is not None
    now = datetime.now(UTC)

    if action == "start":
        ticket.status = "In progress"
        if ticket.fulfillment_started_at is None:
            ticket.fulfillment_started_at = now
        ticket.version += 1
        ticket.updated_at = now
        db.add(
            TicketEvent(
                ticket_id=ticket.id,
                rev=ticket.current_rev,
                actor_id=actor.user_id,
                action="started",
                from_status="Approved",
                to_status="In progress",
                public_note="Equipment fulfillment started",
                audit_details={
                    "support_id": str(actor.user_id),
                    "outcome": "in_progress",
                },
                correlation_id=correlation_id,
                occurred_at=now,
            )
        )
        snapshot = {
            "ticket_id": str(ticket.id),
            "approval_id": str(current_approval.id),
            "revision": ticket.current_rev,
            "ticket_version": ticket.version,
            "result_code": "in_progress",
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

    allocation = allocate_equipment(db, ticket=ticket, revision=revision, allocated_at=now)
    if allocation.allocated:
        ticket.status = "Fulfilled"
        ticket.version += 1
        ticket.updated_at = now
        asset_id_strings = [str(asset_id) for asset_id in allocation.asset_ids]
        db.add_all(
            [
                TicketEvent(
                    ticket_id=ticket.id,
                    rev=ticket.current_rev,
                    actor_id=actor.user_id,
                    action="fulfillment_attempted",
                    from_status="In progress",
                    to_status="In progress",
                    public_note="Equipment allocation verified",
                    audit_details={
                        "item_id": str(revision.item_id),
                        "quantity": revision.quantity,
                        "allocated_asset_ids": asset_id_strings,
                        "outcome": "succeeded",
                    },
                    correlation_id=correlation_id,
                    occurred_at=now,
                ),
                TicketEvent(
                    ticket_id=ticket.id,
                    rev=ticket.current_rev,
                    actor_id=actor.user_id,
                    action="fulfilled",
                    from_status="In progress",
                    to_status="Fulfilled",
                    public_note="Equipment allocated and request fulfilled",
                    audit_details={
                        "item_id": str(revision.item_id),
                        "quantity": revision.quantity,
                        "allocated_asset_ids": asset_id_strings,
                        "outcome": "fulfilled",
                    },
                    correlation_id=correlation_id,
                    occurred_at=now + timedelta(microseconds=1),
                ),
            ]
        )
        result_code = "fulfilled"
    else:
        support_id, support_changed = resolve_support_assignee(db, ticket)
        if support_id is None:
            raise InvalidInput("Support assignment blocked: no eligible Support User available")
        ticket.status = "Needs attention"
        ticket.support_id = support_id
        ticket.version += 1
        ticket.updated_at = now
        reason = allocation.reason or "allocation_failed"
        attempt_note, attention_note = _ALLOCATION_FAILURE_NOTES.get(
            reason, _DEFAULT_ALLOCATION_FAILURE_NOTES
        )
        attempt_details: dict[str, Any] = {
            "item_id": str(revision.item_id),
            "requested_quantity": revision.quantity,
            "reason": reason,
            "outcome": "failed",
        }
        attention_details: dict[str, Any] = {
            "reason": reason,
            "requested_quantity": revision.quantity,
            "support_id": str(support_id),
            "outcome": "needs_attention",
        }
        if reason == "insufficient_inventory":
            attempt_details["available_quantity"] = allocation.available_count
            attention_details["available_quantity"] = allocation.available_count
        failure_events = [
            TicketEvent(
                ticket_id=ticket.id,
                rev=ticket.current_rev,
                actor_id=actor.user_id,
                action="fulfillment_attempted",
                from_status="In progress",
                to_status="In progress",
                public_note=attempt_note,
                audit_details=attempt_details,
                correlation_id=correlation_id,
                occurred_at=now,
            ),
            TicketEvent(
                ticket_id=ticket.id,
                rev=ticket.current_rev,
                actor_id=actor.user_id,
                action="needs_attention",
                from_status="In progress",
                to_status="Needs attention",
                public_note=attention_note,
                audit_details=attention_details,
                correlation_id=correlation_id,
                occurred_at=now + timedelta(microseconds=1),
            ),
        ]
        if support_changed:
            failure_events.append(
                TicketEvent(
                    ticket_id=ticket.id,
                    rev=ticket.current_rev,
                    actor_id=None,
                    action="assigned",
                    from_status="Needs attention",
                    to_status="Needs attention",
                    public_note="Assigned to IT Support",
                    audit_details={
                        "support_id": str(support_id),
                        "outcome": "assigned",
                    },
                    correlation_id=correlation_id,
                    occurred_at=now + timedelta(microseconds=2),
                )
            )
        db.add_all(failure_events)
        result_code = "needs_attention"

    snapshot = {
        "ticket_id": str(ticket.id),
        "approval_id": str(current_approval.id),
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


def execute_equipment_support_action(
    engine: Engine,
    actor: Actor,
    *,
    ticket_id: UUID,
    action: str,
    revision: int,
    ticket_version: int,
    idempotency_key: str,
    correlation_id: UUID | None = None,
) -> SupportActionResult:
    """Execute an assigned Support User's equipment fulfillment action (start or complete)."""
    if action not in EQUIPMENT_FULFILLMENT_ACTIONS:
        raise InvalidInput("Unsupported equipment fulfillment action")
    if type(revision) is not int or revision < 1:
        raise InvalidInput("Revision must be a positive integer")
    if type(ticket_version) is not int or ticket_version < 1:
        raise InvalidInput("Ticket version must be a positive integer")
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
        },
    )
    corr_id = correlation_id or uuid4()

    try:
        with Session(engine) as db, db.begin():
            return _execute_equipment_action_tx(
                db,
                actor,
                principal_key=principal_key,
                ticket_id=ticket_id,
                action=action,
                revision_num=revision,
                ticket_version=ticket_version,
                idempotency_key=validated_key,
                input_digest=input_digest,
                correlation_id=corr_id,
            )
    except IntegrityError as exc:
        if is_receipt_conflict(exc):
            with Session(engine) as db, db.begin():
                ticket = _lock_support_ticket(db, actor, ticket_id)
                winning = find_receipt(db, principal_key, SUPPORT_ACTION_OPERATION, validated_key)
                if winning is None:
                    raise Conflict from None
                return _replay_support_receipt(ticket.id, winning, input_digest)
        raise
