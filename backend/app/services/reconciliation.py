"""Inspect committed fulfillment evidence before support follow-up or recovery."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    AccessGrant,
    Approval,
    EquipmentAllocation,
    Revision,
    Ticket,
    TicketEvent,
)
from app.services import access
from app.services.approvals import resolve_eligible_approver, resolve_support_assignee
from app.services.authorization import Conflict, require_support_action
from app.services.fulfillment import (
    SUPPORT_ACTION_OPERATION,
    SupportActionResult,
    _lock_support_ticket,
    _replay_support_receipt,
)
from app.services.intake import InvalidInput
from app.services.receipts import (
    SYSTEM_PRINCIPAL,
    compute_input_digest,
    find_receipt,
    is_receipt_conflict,
    record_receipt,
    user_principal,
)
from app.services.revisions import current_approval, event, open_approval
from app.services.support import _normalize_note

FOLLOW_UP = frozenset({"record_work", "reconcile", "retry", "close_failed"})
RECOVERY_OPERATION = "ticket.reconcile"


@dataclass(frozen=True)
class Evidence:
    outcome: Literal["verified", "absent", "unknown"]
    details: dict = field(default_factory=dict)


def inspect_effect(db, ticket, revision) -> Evidence:
    success = db.scalars(
        select(TicketEvent).where(
            TicketEvent.ticket_id == ticket.id,
            TicketEvent.rev == revision.rev,
            TicketEvent.action.in_(("fulfilled", "reconciled")),
            TicketEvent.to_status == "Fulfilled",
        )
    ).all()
    details = {}
    if ticket.category == "equipment":
        allocations = db.scalars(
            select(EquipmentAllocation)
            .where(EquipmentAllocation.ticket_id == ticket.id)
            .order_by(EquipmentAllocation.asset_id)
        ).all()
        if not allocations:
            return Evidence("unknown" if success else "absent")
        if len(allocations) != revision.quantity or any(
            (row.rev, row.item_id, row.requester_id)
            != (revision.rev, revision.item_id, ticket.requester_id)
            for row in allocations
        ):
            return Evidence("unknown")
        details["allocated_asset_ids"] = [str(row.asset_id) for row in allocations]
        if any(
            (claimed := entry.audit_details.get("allocated_asset_ids")) is not None
            and (not isinstance(claimed, list) or sorted(claimed) != details["allocated_asset_ids"])
            for entry in success
        ):
            return Evidence("unknown")
        details["outcome"] = "fulfilled"
    else:
        grant = access._entitlement(db, ticket, revision)
        direct = db.get(AccessGrant, ticket.id)
        if grant is None:
            return Evidence("unknown" if success or direct else "absent")
        if (direct and direct.ticket_id != grant.ticket_id) or not access._matches_source(
            db, grant, ticket, revision
        ):
            return Evidence("unknown")
        if success:
            # With a recorded outcome, the source and effect must both still match.
            details["outcome"] = access.verified_outcome(db, ticket, revision)
            if not details["outcome"]:
                return Evidence("unknown")
        else:
            details["outcome"] = "fulfilled" if grant.ticket_id == ticket.id else "already_held"
        if details["outcome"] == "already_held":
            details["source_ticket_id"] = str(grant.ticket_id)

    if (
        ticket.fulfillment_started_at is None
        or db.scalar(
            select(Approval.id)
            .where(
                Approval.ticket_id == ticket.id,
                Approval.rev == revision.rev,
                Approval.decision == "approved",
                Approval.approver_id != ticket.requester_id,
            )
            .limit(1)
        )
        is None
    ):
        return Evidence("unknown")
    return Evidence("verified", details)


def _snapshot(ticket, approval_id, result):
    return {
        "ticket_id": str(ticket.id),
        "approval_id": str(approval_id) if approval_id else None,
        "revision": ticket.current_rev,
        "ticket_version": ticket.version,
        "result_code": result,
    }


def _reconcile(db, ticket, evidence, actor_id, correlation_id, now):
    previous = ticket.status
    if evidence.outcome == "verified":
        ticket.status = "Fulfilled"
        note = (
            "Requested access was already held"
            if evidence.details["outcome"] == "already_held"
            else "Previously completed fulfillment verified"
        )
        details = evidence.details
        result = "fulfilled"
    else:
        note = (
            "No completed fulfillment verified"
            if evidence.outcome == "absent"
            else "Fulfillment outcome remains uncertain"
        )
        details = {"outcome": evidence.outcome}
        result = "needs_attention"
    db.add(event(ticket, actor_id, correlation_id, now, "reconciled", previous, note, **details))
    return result


def _follow_up(db, ticket, actor, action, note, correlation_id):
    previous = ticket.status
    now = datetime.now(UTC)
    approval_id = None
    if action == "record_work":
        db.add(
            event(
                ticket,
                actor.user_id,
                correlation_id,
                now,
                "work_recorded",
                previous,
                note,
                outcome="work_recorded",
            )
        )
        result = "work_recorded"
    else:
        approval = current_approval(db, ticket)
        revision = db.get(Revision, (ticket.id, ticket.current_rev))
        evidence = inspect_effect(db, ticket, revision)
        if action == "reconcile":
            result = _reconcile(db, ticket, evidence, actor.user_id, correlation_id, now)
        else:
            if evidence.outcome != "absent":
                raise Conflict
            approver_id, block_reason = resolve_eligible_approver(db, ticket, revision)
            if action == "close_failed":
                if approver_id is not None:
                    raise Conflict
                ticket.status = "Failed"
                db.add(
                    event(
                        ticket,
                        actor.user_id,
                        correlation_id,
                        now,
                        "failed",
                        previous,
                        note,
                        reason=block_reason,
                        outcome="failed",
                    )
                )
                result = "failed"
            else:
                if approver_id is None:
                    raise Conflict
                if (
                    not approval
                    or approval.rev != revision.rev
                    or approval.decision != "approved"
                    or approval.approver_id != approver_id
                ):
                    approval_id = open_approval(
                        db,
                        ticket,
                        approver_id,
                        actor.user_id,
                        correlation_id,
                        now,
                        previous,
                        reroute=True,
                    )
                    result = "reapproval_required"
                else:
                    approval_id = approval.id
                    ticket.status = "In progress"
                    if ticket.fulfillment_started_at is None:
                        ticket.fulfillment_started_at = now
                    db.add(
                        event(
                            ticket,
                            actor.user_id,
                            correlation_id,
                            now,
                            "retried",
                            previous,
                            "Fulfillment retry authorized after verifying absence",
                            approval_id=str(approval_id),
                            attempt_version=ticket.version + 1,
                            outcome="in_progress",
                        )
                    )
                    result = "in_progress"
    ticket.version += 1
    ticket.updated_at = now
    return _snapshot(ticket, approval_id, result)


def support_follow_up(
    engine,
    actor,
    *,
    ticket_id,
    action,
    revision,
    ticket_version,
    note,
    idempotency_key,
    correlation_id,
):
    if action in {"record_work", "close_failed"}:
        note = _normalize_note("record_work", note)
    elif note is not None:
        raise InvalidInput("A note is supported only when recording work or closing a ticket")
    principal = user_principal(actor.user_id)
    digest = compute_input_digest(
        SUPPORT_ACTION_OPERATION,
        {
            "ticket_id": str(ticket_id),
            "action": action,
            "revision": revision,
            "ticket_version": ticket_version,
            "note": note,
        },
    )
    try:
        with Session(engine) as db, db.begin():
            db.connection().exec_driver_sql("SET LOCAL statement_timeout = 3000")
            ticket = _lock_support_ticket(db, actor, ticket_id)
            receipt = find_receipt(db, principal, SUPPORT_ACTION_OPERATION, idempotency_key)
            if receipt:
                return _replay_support_receipt(ticket.id, receipt, digest)
            require_support_action(actor, ticket, action, revision, ticket_version)
            if action not in FOLLOW_UP or ticket.category not in {"equipment", "access"}:
                raise Conflict
            snapshot = _follow_up(db, ticket, actor, action, note, correlation_id)
            record_receipt(
                db,
                principal_key=principal,
                operation=SUPPORT_ACTION_OPERATION,
                idempotency_key=idempotency_key,
                input_digest=digest,
                resource_id=ticket.id,
                http_status=200,
                response_snapshot=snapshot,
            )
            return SupportActionResult(http_status=200, snapshot=snapshot, replayed=False)
    except IntegrityError as exc:
        if not is_receipt_conflict(exc):
            raise
        with Session(engine) as db, db.begin():
            db.connection().exec_driver_sql("SET LOCAL statement_timeout = 3000")
            ticket = _lock_support_ticket(db, actor, ticket_id)
            receipt = find_receipt(db, principal, SUPPORT_ACTION_OPERATION, idempotency_key)
            if receipt:
                return _replay_support_receipt(ticket.id, receipt, digest)
        raise Conflict from None


def recover_open_attempt(engine, ticket_id: UUID, correlation_id):
    """Recover committed effects. Only a durable access retry can run a new simulation."""
    with Session(engine) as db, db.begin():
        db.connection().exec_driver_sql("SET LOCAL statement_timeout = 3000")
        ticket = db.get(Ticket, ticket_id, with_for_update=True)
        if (
            not ticket
            or ticket.status != "In progress"
            or ticket.category not in {"equipment", "access"}
        ):
            return None
        approval = current_approval(db, ticket)
        if (
            ticket.category == "access"
            and approval
            and access.retry_authorization(db, ticket, approval)
        ):
            return approval.id
        if ticket.category != "equipment":
            return None
        revision = db.get(Revision, (ticket.id, ticket.current_rev))
        evidence = inspect_effect(db, ticket, revision)
        if evidence.outcome == "absent":
            return None  # An ordinary equipment start still awaits manual completion.

        now = datetime.now(UTC)
        key = f"{ticket.id}/{ticket.current_rev}/{ticket.version}"
        if evidence.outcome == "unknown":
            support_id, changed = resolve_support_assignee(db, ticket)
            if support_id is None:
                raise Conflict
            ticket.status, ticket.support_id = "Needs attention", support_id
            db.add(
                event(
                    ticket,
                    None,
                    correlation_id,
                    now,
                    "needs_attention",
                    "In progress",
                    "Fulfillment outcome requires IT Support review",
                    outcome="unknown",
                )
            )
            if changed:
                db.add(
                    event(
                        ticket,
                        None,
                        correlation_id,
                        now + timedelta(microseconds=1),
                        "assigned",
                        ticket.status,
                        "Assigned to IT Support",
                        support_id=str(support_id),
                    )
                )
            result = "needs_attention"
        else:
            result = _reconcile(db, ticket, evidence, None, correlation_id, now)
        ticket.version += 1
        ticket.updated_at = now
        record_receipt(
            db,
            principal_key=SYSTEM_PRINCIPAL,
            operation=RECOVERY_OPERATION,
            idempotency_key=key,
            input_digest=compute_input_digest(RECOVERY_OPERATION, {"scope": key}),
            resource_id=ticket.id,
            http_status=200,
            response_snapshot=_snapshot(ticket, None, result),
        )
        return None
