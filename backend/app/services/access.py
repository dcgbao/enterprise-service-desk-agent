"""Internal simulated grants. Each transaction reopens the approved revision under lock."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db.models import AccessGrant, Approval, Revision, Ticket, TicketEvent, UserRole
from app.services.approvals import resolve_eligible_approver, resolve_support_assignee
from app.services.authorization import Conflict, Role
from app.services.receipts import (
    SYSTEM_PRINCIPAL,
    compute_input_digest,
    find_receipt,
    record_receipt,
    require_matching_digest,
)

START = "access.start"
COMPLETE = "access.complete"


def _scope(db: Session, approval_id: UUID):
    connection = db.connection(execution_options={"isolation_level": "READ COMMITTED"})
    connection.exec_driver_sql("SET LOCAL statement_timeout = 3000")
    ticket = db.scalar(
        select(Ticket)
        .join(Approval, Approval.ticket_id == Ticket.id)
        .where(Approval.id == approval_id, Ticket.category == "access")
        .with_for_update(of=Ticket)
    )
    approval = db.get(Approval, approval_id, with_for_update=True) if ticket else None
    if (
        not attachment_valid(ticket, approval)
        or approval.decision != "approved"
        or approval.decided_at is None
    ):
        raise Conflict
    revision = db.get(Revision, (ticket.id, approval.rev))
    if not revision or revision.category != "access":
        raise Conflict
    return ticket, approval, revision


def attachment_valid(ticket: Ticket | None, approval: Approval | None) -> bool:
    return bool(
        ticket
        and approval
        and approval.ticket_id == ticket.id
        and ticket.current_rev == approval.rev
        and approval.invalidated_at is None
        and approval.approver_id != ticket.requester_id
    )


def _block_reason(db, ticket, approval, revision):
    candidate, reason = resolve_eligible_approver(db, ticket, revision)
    if candidate != approval.approver_id:
        return reason or "authority_changed"
    role = db.scalar(
        select(UserRole.user_id)
        .where(UserRole.user_id == ticket.requester_id, UserRole.role == Role.REQUESTER)
        .with_for_update(read=True)
    )
    return None if role else "requester_role_revoked"


def _entitlement(db, ticket, revision):
    return db.scalar(
        select(AccessGrant).where(
            AccessGrant.requester_id == ticket.requester_id,
            AccessGrant.app_id == revision.app_id,
            AccessGrant.level == revision.level,
        )
    )


def _matches_source(db, grant, ticket, revision):
    if grant.ticket_id == ticket.id:
        return grant.rev == revision.rev
    source = db.get(Ticket, grant.ticket_id)
    # The FK binds the grant to its immutable source revision, and fulfillment is terminal.
    return (
        source is not None
        and source.category == "access"
        and (source.status == "Fulfilled" and source.current_rev == grant.rev)
    )


def verified_outcome(db, ticket: Ticket, revision: Revision) -> str | None:
    """Check the exact entitlement and the committed success event before replay."""
    grant = _entitlement(db, ticket, revision)
    if not grant or not _matches_source(db, grant, ticket, revision):
        return None
    events = db.scalars(
        select(TicketEvent).where(
            TicketEvent.ticket_id == ticket.id,
            TicketEvent.rev == revision.rev,
            TicketEvent.to_status == "Fulfilled",
            TicketEvent.action.in_(("fulfilled", "reconciled")),
            TicketEvent.occurred_at >= grant.granted_at,
        )
    )
    for event in events:
        if grant.ticket_id == ticket.id:
            return "fulfilled"
        if event.audit_details.get("outcome") == "already_held" and event.audit_details.get(
            "source_ticket_id"
        ) == str(grant.ticket_id):
            return "already_held"
    return None


def _snapshot(ticket, approval, result):
    return {
        "ticket_id": str(ticket.id),
        "approval_id": str(approval.id),
        "revision": approval.rev,
        "ticket_version": ticket.version,
        "result_code": result,
    }


def _retry_event(db, ticket, approval):
    return db.scalar(
        select(TicketEvent)
        .where(
            TicketEvent.ticket_id == ticket.id,
            TicketEvent.rev == approval.rev,
            TicketEvent.action == "retried",
            TicketEvent.audit_details["approval_id"].as_string() == str(approval.id),
        )
        .order_by(TicketEvent.occurred_at.desc(), TicketEvent.id.desc())
        .limit(1)
    )


def retry_authorization(db, ticket, approval):
    retry = _retry_event(db, ticket, approval)
    if retry and retry.audit_details.get("attempt_version") == ticket.version:
        return retry
    return None


def _key(db, ticket, approval):
    key = f"{ticket.id}/{approval.rev}/{approval.id}"
    retry = _retry_event(db, ticket, approval)
    return f"{key}/retry/{retry.audit_details['attempt_version']}" if retry else key


def _receipt(db, ticket, approval, operation, result):
    key = _key(db, ticket, approval)
    snapshot = _snapshot(ticket, approval, result)
    record_receipt(
        db,
        principal_key=SYSTEM_PRINCIPAL,
        operation=operation,
        idempotency_key=key,
        input_digest=compute_input_digest(operation, {"scope": key}),
        resource_id=ticket.id,
        http_status=200,
        response_snapshot=snapshot,
    )
    return snapshot


def _saved(db, ticket, approval, operation):
    key = _key(db, ticket, approval)
    receipt = find_receipt(db, SYSTEM_PRINCIPAL, operation, key)
    if receipt:
        require_matching_digest(receipt, compute_input_digest(operation, {"scope": key}))
        return receipt.response_snapshot
    return None


def _event(ticket, approval, correlation_id, now, action, previous, status, note, **details):
    return TicketEvent(
        ticket_id=ticket.id,
        rev=approval.rev,
        actor_id=None,
        action=action,
        from_status=previous,
        to_status=status,
        public_note=note,
        occurred_at=now,
        correlation_id=correlation_id,
        audit_details={"approval_id": str(approval.id), **details},
    )


def _handoff(db, ticket, approval, correlation_id, reason, operation):
    support, changed = resolve_support_assignee(db, ticket)
    if support is None:
        # Preserve the retryable record when an eligible assignee cannot be persisted.
        raise Conflict
    now = datetime.now(UTC)
    previous = ticket.status
    ticket.status, ticket.support_id = "Needs attention", support
    ticket.version += 1
    ticket.updated_at = now
    if previous == "In progress":
        db.add(
            _event(
                ticket,
                approval,
                correlation_id,
                now,
                "fulfillment_attempted",
                previous,
                previous,
                "Access grant could not be confirmed",
                outcome=reason,
            )
        )
    db.add(
        _event(
            ticket,
            approval,
            correlation_id,
            now + timedelta(microseconds=1),
            "needs_attention",
            previous,
            ticket.status,
            "Access request needs IT Support review",
            reason=reason,
            outcome="needs_attention",
        )
    )
    if changed:
        db.add(
            _event(
                ticket,
                approval,
                correlation_id,
                now + timedelta(microseconds=2),
                "assigned",
                ticket.status,
                ticket.status,
                "Assigned to IT Support",
                support_id=str(support),
            )
        )
    return _receipt(db, ticket, approval, operation, "needs_attention")


def simulate_grant(db, ticket, revision):
    """The unique entitlement key serializes competing grants across different tickets."""
    db.execute(
        insert(AccessGrant)
        .values(
            ticket_id=ticket.id,
            rev=revision.rev,
            requester_id=ticket.requester_id,
            app_id=revision.app_id,
            level=revision.level,
        )
        .on_conflict_do_nothing(
            index_elements=[AccessGrant.requester_id, AccessGrant.app_id, AccessGrant.level]
        )
        .returning(AccessGrant.ticket_id)
    ).scalar_one_or_none()


def _start(engine, approval_id, correlation_id):
    with Session(engine) as db, db.begin():
        ticket, approval, revision = _scope(db, approval_id)
        if ticket.status == "Fulfilled":
            outcome = verified_outcome(db, ticket, revision)
            if outcome:
                saved = _saved(db, ticket, approval, COMPLETE)
                if saved and saved["result_code"] != outcome:
                    raise Conflict
                return saved or _snapshot(ticket, approval, outcome)
            raise Conflict
        if ticket.status == "Needs attention" and ticket.support_id:
            return (
                _saved(db, ticket, approval, COMPLETE)
                or _saved(db, ticket, approval, START)
                or _snapshot(ticket, approval, "needs_attention")
            )
        if (
            ticket.status == "In progress"
            and ticket.fulfillment_started_at
            and (not approval.workflow_consumed_at or retry_authorization(db, ticket, approval))
        ):
            return None
        if ticket.status != "Approved" or approval.workflow_consumed_at:
            raise Conflict
        reason = _block_reason(db, ticket, approval, revision)
        if reason and reason != "requester_role_revoked" and ticket.fulfillment_started_at is None:
            # The approval recovery path rechecks and repairs a stale pre-start route.
            raise Conflict
        if reason:
            return _handoff(db, ticket, approval, correlation_id, reason, START)
        now = datetime.now(UTC)
        ticket.status = "In progress"
        if ticket.fulfillment_started_at is None:
            ticket.fulfillment_started_at = now
        ticket.version += 1
        ticket.updated_at = now
        db.add(
            _event(
                ticket,
                approval,
                correlation_id,
                now,
                "started",
                "Approved",
                ticket.status,
                "Simulated access grant execution started",
                outcome="started",
            )
        )
        _receipt(db, ticket, approval, START, "started")
        return None


def _complete(engine, approval_id, correlation_id):
    with Session(engine) as db, db.begin():
        ticket, approval, revision = _scope(db, approval_id)
        if ticket.status == "Fulfilled":
            outcome = verified_outcome(db, ticket, revision)
            saved = _saved(db, ticket, approval, COMPLETE)
            if not outcome or not saved or saved["result_code"] != outcome:
                raise Conflict
            return saved
        if ticket.status == "Needs attention" and ticket.support_id:
            saved = _saved(db, ticket, approval, COMPLETE)
            if saved:
                return saved
        retry = retry_authorization(db, ticket, approval)
        if (
            ticket.status != "In progress"
            or not ticket.fulfillment_started_at
            or (approval.workflow_consumed_at and not retry)
        ):
            raise Conflict
        if retry:
            assignee, _ = resolve_support_assignee(db, ticket)
            if not assignee or assignee != ticket.support_id or assignee != retry.actor_id:
                return _handoff(
                    db, ticket, approval, correlation_id, "support_authority_changed", COMPLETE
                )
        reason = _block_reason(db, ticket, approval, revision)
        if reason:
            return _handoff(db, ticket, approval, correlation_id, reason, COMPLETE)

        # A grant from an obsolete revision of this same ticket must not satisfy the attempt.
        direct = db.get(AccessGrant, ticket.id)
        if direct and (direct.rev, direct.app_id, direct.level) != (
            revision.rev,
            revision.app_id,
            revision.level,
        ):
            return _handoff(db, ticket, approval, correlation_id, "unverified_source", COMPLETE)
        if direct is None:
            simulate_grant(db, ticket, revision)
        # Use a fresh statement after ON CONFLICT, which can wait for a concurrent ticket.
        grant = _entitlement(db, ticket, revision)
        if grant is None or not _matches_source(db, grant, ticket, revision):
            return _handoff(db, ticket, approval, correlation_id, "unconfirmed", COMPLETE)
        already_held = grant.ticket_id != ticket.id
        result = "already_held" if already_held else "fulfilled"
        note = (
            "Requested access was already held"
            if already_held
            else "Simulated access grant verified"
        )
        details = {"outcome": result}
        if already_held:
            details["source_ticket_id"] = str(grant.ticket_id)
        now = max(datetime.now(UTC), grant.granted_at)
        ticket.status = "Fulfilled"
        ticket.version += 1
        ticket.updated_at = now
        db.add_all(
            [
                _event(
                    ticket,
                    approval,
                    correlation_id,
                    now,
                    "fulfillment_attempted",
                    "In progress",
                    "In progress",
                    "Checked simulated entitlement",
                    outcome=result,
                ),
                _event(
                    ticket,
                    approval,
                    correlation_id,
                    now + timedelta(microseconds=1),
                    "fulfilled",
                    "In progress",
                    ticket.status,
                    note,
                    **details,
                ),
            ]
        )
        return _receipt(db, ticket, approval, COMPLETE, result)


def fulfill_access(engine, approval_id: UUID, correlation_id: UUID) -> dict:
    """Start or recover a simulated grant using only a server-owned approval reference."""
    saved = _start(engine, approval_id, correlation_id)
    return saved if saved is not None else _complete(engine, approval_id, correlation_id)
