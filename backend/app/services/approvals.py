"""Approval queue views and atomic approval decision recording."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Engine, and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    AccessRule,
    Application,
    Approval,
    CommandReceipt,
    EquipmentItem,
    Revision,
    Ticket,
    TicketEvent,
    User,
    UserRole,
)
from app.services.authorization import (
    Actor,
    Conflict,
    Inaccessible,
    Role,
    active_role,
    assigned_approvals,
    require_decision,
)
from app.services.intake import InvalidInput
from app.services.receipts import (
    compute_input_digest,
    find_receipt,
    is_receipt_conflict,
    record_receipt,
    require_matching_digest,
    user_principal,
    validate_idempotency_key,
)

DECISION_OPERATION = "approval.record_decision"
MAX_REASON_LENGTH = 2000
VALID_DECISIONS = frozenset({"approve", "reject"})


@dataclass(frozen=True)
class ApprovalView:
    approval_id: UUID
    ticket_id: UUID
    category: str
    revision: int
    current_rev: int
    ticket_version: int
    ticket_status: str
    decision: str
    decision_reason: str | None
    decided_at: datetime | None
    invalidated_at: datetime | None
    requester_id: UUID
    requester_display_name: str
    priority: str
    response_due_at: datetime
    disposition_due_at: datetime
    justification: str
    item_id: UUID | None
    item_name: str | None
    quantity: int | None
    app_id: UUID | None
    app_name: str | None
    level: str | None
    allowed_actions: tuple[str, ...]


@dataclass(frozen=True)
class DecisionResult:
    http_status: int
    snapshot: dict[str, Any]
    replayed: bool


class StaleAuthorityRepaired(Inaccessible):
    """Internal signal that a stale pending route was repaired and must commit before 404."""

    def __init__(self, replacement: UUID | None):
        self.replacement = replacement


def _derive_allowed_actions(approval: Approval, ticket: Ticket) -> tuple[str, ...]:
    if (
        approval.decision == "pending"
        and approval.invalidated_at is None
        and approval.rev == ticket.current_rev
        and ticket.status == "Pending approval"
    ):
        return ("approve", "reject")
    return ()


def _build_approval_view(
    approval: Approval,
    ticket: Ticket,
    revision: Revision,
    requester: User,
    item: EquipmentItem | None,
    application: Application | None,
) -> ApprovalView:
    return ApprovalView(
        approval_id=approval.id,
        ticket_id=ticket.id,
        category=ticket.category,
        revision=revision.rev,
        current_rev=ticket.current_rev,
        ticket_version=ticket.version,
        ticket_status=ticket.status,
        decision=approval.decision,
        decision_reason=approval.reason,
        decided_at=approval.decided_at,
        invalidated_at=approval.invalidated_at,
        requester_id=requester.id,
        requester_display_name=requester.display_name,
        priority=revision.priority,
        response_due_at=revision.response_due_at,
        disposition_due_at=revision.disposition_due_at,
        justification=revision.justification or "",
        item_id=revision.item_id,
        item_name=item.normalized_name if item is not None else None,
        quantity=revision.quantity,
        app_id=revision.app_id,
        app_name=application.name if application is not None else None,
        level=revision.level,
        allowed_actions=_derive_allowed_actions(approval, ticket),
    )


def list_assigned_approvals(engine: Engine, actor: Actor) -> list[ApprovalView]:
    """Return actionable pending approvals under the actor's current organizational authority."""
    if Role.APPROVER not in actor.roles:
        return []
    with Session(engine) as db:
        rows = db.execute(
            select(Approval, Ticket, Revision, User, EquipmentItem, Application)
            .where(
                active_role(actor, Role.APPROVER),
                Approval.id.in_(assigned_approvals(actor).with_only_columns(Approval.id)),
            )
            .join(Ticket, Ticket.id == Approval.ticket_id)
            .join(
                Revision,
                (Revision.ticket_id == Ticket.id) & (Revision.rev == Approval.rev),
            )
            .join(User, User.id == Ticket.requester_id)
            .outerjoin(EquipmentItem, EquipmentItem.id == Revision.item_id)
            .outerjoin(Application, Application.id == Revision.app_id)
            .order_by(Ticket.created_at.asc(), Approval.id.asc())
        ).all()
        return [_build_approval_view(*row) for row in rows]


def get_assigned_approval(engine: Engine, actor: Actor, approval_id: UUID) -> ApprovalView:
    """Return an approval visible to its assigned Approver under current authority.

    Separates authority checks from pending-only queue filters so an authorized
    Approver can reload decided, invalidated, or stale approvals with derived
    allowed_actions, while lost authority returns Inaccessible (404).
    """
    return _read_assigned_approval(engine, actor, Approval.id == approval_id)


def get_ticket_approval(engine: Engine, actor: Actor, ticket_id: UUID) -> ApprovalView:
    """Ticket detail may expose only the current, non-invalidated approval."""
    return _read_assigned_approval(
        engine, actor, Ticket.id == ticket_id,
        Approval.rev == Ticket.current_rev, Approval.invalidated_at.is_(None),
    )


def _read_assigned_approval(engine: Engine, actor: Actor, *scope) -> ApprovalView:
    if Role.APPROVER not in actor.roles:
        raise Inaccessible
    with Session(engine) as db:
        row = db.execute(
            select(Approval, Ticket, Revision, User, EquipmentItem, Application)
            .join(Ticket, Ticket.id == Approval.ticket_id)
            .join(
                Revision,
                (Revision.ticket_id == Ticket.id) & (Revision.rev == Approval.rev),
            )
            .join(User, User.id == Ticket.requester_id)
            .outerjoin(EquipmentItem, EquipmentItem.id == Revision.item_id)
            .outerjoin(Application, Application.id == Revision.app_id)
            .where(
                *scope,
                active_role(actor, Role.APPROVER),
                Approval.approver_id == actor.user_id,
                Ticket.requester_id != actor.user_id,
                or_(
                    and_(Ticket.category == "equipment", User.manager_id == actor.user_id),
                    and_(
                        Ticket.category == "access",
                        Application.owner_id == actor.user_id,
                        Application.active,
                    ),
                ),
            )
        ).one_or_none()
        if row is None:
            raise Inaccessible
        return _build_approval_view(*row)


def select_eligible_support_user(db: Session, requester_id: UUID) -> UUID | None:
    """Deterministically select and share-lock an active Support User distinct from Requester."""
    return db.scalar(
        select(User.id)
        .join(UserRole, UserRole.user_id == User.id)
        .where(User.active, UserRole.role == Role.SUPPORT, User.id != requester_id)
        .order_by(User.id.asc())
        .limit(1)
        .with_for_update(read=True)
    )


def resolve_support_assignee(db: Session, ticket: Ticket) -> tuple[UUID | None, bool]:
    """Revalidate an existing Support User under FOR SHARE or select an eligible replacement.

    Returns (support_id, assignment_changed). Never selects the Requester.
    """
    if ticket.support_id is not None and ticket.support_id != ticket.requester_id:
        current = db.scalar(
            select(User.id)
            .join(UserRole, UserRole.user_id == User.id)
            .where(User.id == ticket.support_id, User.active, UserRole.role == Role.SUPPORT)
            .with_for_update(read=True)
        )
        if current is not None:
            return current, False
    replacement = select_eligible_support_user(db, ticket.requester_id)
    if replacement is None:
        return None, False
    return replacement, True


def _normalize_reason(decision: str, reason: str | None) -> str | None:
    if reason is not None and not isinstance(reason, str):
        raise InvalidInput("Reason must be text")
    if isinstance(reason, str):
        if "\x00" in reason:
            raise InvalidInput("Reason contains invalid characters")
        if len(reason) > MAX_REASON_LENGTH:
            raise InvalidInput("Reason exceeds maximum length")
        cleaned: str | None = reason.strip() or None
    else:
        cleaned = None
    if decision == "reject" and cleaned is None:
        raise InvalidInput("Rejection requires a non-empty reason")
    return cleaned


def _replay_decision_receipt(
    approval_id: UUID,
    ticket_id: UUID,
    receipt: CommandReceipt,
    expected_digest: str,
) -> DecisionResult:
    require_matching_digest(receipt, expected_digest)
    snapshot = dict(receipt.response_snapshot)
    if (
        receipt.resource_id != approval_id
        or snapshot.get("approval_id") != str(approval_id)
        or snapshot.get("ticket_id") != str(ticket_id)
    ):
        raise Conflict
    return DecisionResult(http_status=receipt.http_status, snapshot=snapshot, replayed=True)


def _has_current_authority(
    db: Session, ticket: Ticket, approval: Approval, actor_id: UUID
) -> bool:
    if ticket.category == "equipment":
        return (
            db.scalar(
                select(User.id)
                .where(User.id == ticket.requester_id, User.manager_id == actor_id)
                .with_for_update(read=True)
            )
            is not None
        )
    if ticket.category == "access":
        return (
            db.scalar(
                select(Application.id)
                .join(Revision, Revision.app_id == Application.id)
                .where(
                    Revision.ticket_id == ticket.id,
                    Revision.rev == approval.rev,
                    Application.owner_id == actor_id,
                    Application.active,
                )
                .with_for_update(read=True, of=Application)
            )
            is not None
        )
    return False


def resolve_eligible_approver(
    db: Session, ticket: Ticket, revision: Revision
) -> tuple[UUID | None, str | None]:
    """Resolve the currently eligible Approver, or return block reason."""
    requester = db.scalar(
        select(User).where(User.id == ticket.requester_id).with_for_update(read=True)
    )
    if requester is None or not requester.active:
        return None, "requester_inactive"

    if ticket.category == "equipment":
        item = db.scalar(
            select(EquipmentItem)
            .where(EquipmentItem.id == revision.item_id, EquipmentItem.active)
            .with_for_update(read=True)
        )
        if item is None:
            return None, "item_inactive"
        candidate_id = requester.manager_id
    elif ticket.category == "access":
        application = db.scalar(
            select(Application)
            .where(Application.id == revision.app_id, Application.active)
            .with_for_update(read=True)
        )
        if application is None:
            return None, "application_inactive"
        rule = db.scalar(
            select(AccessRule)
            .where(
                AccessRule.app_id == application.id,
                AccessRule.level == revision.level,
                AccessRule.department == requester.department,
            )
            .with_for_update(read=True)
        )
        if rule is None:
            return None, "access_rule_revoked"
        candidate_id = application.owner_id
    else:
        return None, "unsupported_category"

    if candidate_id is None or candidate_id == requester.id:
        return None, "invalid_approver"

    eligible = db.scalar(
        select(User.id)
        .join(UserRole, UserRole.user_id == User.id)
        .where(User.id == candidate_id, User.active, UserRole.role == Role.APPROVER)
        .with_for_update(read=True)
    )
    if eligible is None:
        return None, "ineligible_approver"
    return eligible, None


def repair_stale_route(
    db: Session,
    ticket: Ticket,
    stale_approval: Approval,
    correlation_id: UUID,
) -> UUID | None:
    """Invalidate a stale pre-fulfillment approval and reroute or escalate to Needs attention.

    Return without mutating state if routing is blocked and no eligible
    Support User exists, preventing an unassigned Needs attention ticket.
    """
    previous_status = ticket.status
    if (
        previous_status not in {"Pending approval", "Approved"}
        or ticket.fulfillment_started_at is not None
        or stale_approval.invalidated_at is not None
        or stale_approval.ticket_id != ticket.id
        or stale_approval.rev != ticket.current_rev
        or stale_approval.decision == "rejected"
    ):
        return None
    revision = db.get(Revision, (ticket.id, ticket.current_rev))
    if revision is None:
        raise RuntimeError("Missing current revision for ticket")

    replacement_id, block_reason = resolve_eligible_approver(db, ticket, revision)
    if replacement_id == stale_approval.approver_id:
        return None
    support_id: UUID | None = None
    support_changed = False
    if replacement_id is None:
        support_id, support_changed = resolve_support_assignee(db, ticket)
        if support_id is None:
            return None

    now = datetime.now(UTC)
    stale_approval.invalidated_at = now
    db.flush()

    events: list[TicketEvent] = [
        TicketEvent(
            ticket_id=ticket.id,
            rev=ticket.current_rev,
            actor_id=None,
            action="invalidated",
            from_status=previous_status,
            to_status=previous_status,
            public_note="Previous approval invalidated due to authority change",
            audit_details={
                "approval_id": str(stale_approval.id),
                "reason": "authority_changed",
                "outcome": "invalidated",
            },
            correlation_id=correlation_id,
            occurred_at=now,
        )
    ]

    if replacement_id is not None:
        replacement = Approval(
            ticket_id=ticket.id,
            rev=ticket.current_rev,
            approver_id=replacement_id,
            decision="pending",
        )
        ticket.status = "Pending approval"
        ticket.support_id = None
        db.add(replacement)
        db.flush()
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
                public_note="Request rerouted to current approval authority",
                audit_details={
                    "previous_approval_id": str(stale_approval.id),
                    "new_approval_id": str(replacement.id),
                    "approver_id": str(replacement_id),
                    "outcome": "rerouted",
                },
                correlation_id=correlation_id,
                occurred_at=now + timedelta(microseconds=1),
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
                    "approver_id": str(replacement_id),
                    "routing_basis": (
                        "direct_manager" if ticket.category == "equipment" else "application_owner"
                    ),
                    "outcome": "pending",
                },
                correlation_id=correlation_id,
                occurred_at=now + timedelta(microseconds=2),
            )
        )
    else:
        assert support_id is not None
        ticket.status = "Needs attention"
        ticket.support_id = support_id
        ticket.version += 1
        ticket.updated_at = now
        events.append(
            TicketEvent(
                ticket_id=ticket.id,
                rev=ticket.current_rev,
                actor_id=None,
                action="needs_attention",
                from_status=previous_status,
                to_status="Needs attention",
                public_note="Approval routing is blocked and requires IT Support review",
                audit_details={
                    "reason": block_reason or "routing_blocked",
                    "support_id": str(support_id),
                    "outcome": "needs_attention",
                },
                correlation_id=correlation_id,
                occurred_at=now + timedelta(microseconds=1),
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
                    occurred_at=now + timedelta(microseconds=2),
                )
            )
    db.add_all(events)
    db.flush()
    return replacement.id if replacement_id is not None else None


def _lock_approval_scope(
    db: Session, actor: Actor, approval_id: UUID
) -> tuple[Ticket, Approval]:
    ticket = db.scalar(
        select(Ticket)
        .join(Approval, Approval.ticket_id == Ticket.id)
        .where(
            Approval.id == approval_id,
            Approval.approver_id == actor.user_id,
            Ticket.requester_id != actor.user_id,
        )
        .with_for_update(of=Ticket)
        .execution_options(populate_existing=True)
    )
    if ticket is None:
        raise Inaccessible
    approval = db.scalar(
        select(Approval)
        .where(
            Approval.id == approval_id,
            Approval.ticket_id == ticket.id,
            Approval.approver_id == actor.user_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if approval is None:
        raise Inaccessible
    eligible = db.scalar(
        select(User.id)
        .join(UserRole, UserRole.user_id == User.id)
        .where(User.id == actor.user_id, User.active, UserRole.role == Role.APPROVER)
        .with_for_update(read=True)
    )
    if eligible is None:
        raise Inaccessible
    return ticket, approval


def _record_decision_tx(
    db: Session,
    actor: Actor,
    *,
    principal_key: str,
    approval_id: UUID,
    decision: str,
    revision: int,
    ticket_version: int,
    reason: str | None,
    idempotency_key: str,
    input_digest: str,
    correlation_id: UUID,
) -> DecisionResult:
    ticket, approval = _lock_approval_scope(db, actor, approval_id)

    # Verify current organizational authority BEFORE receipt lookup or digest comparison.
    if not _has_current_authority(db, ticket, approval, actor.user_id):
        if (
            approval.invalidated_at is None
            and approval.decision == "pending"
            and approval.rev == ticket.current_rev
            and ticket.status == "Pending approval"
        ):
            replacement = repair_stale_route(db, ticket, approval, correlation_id)
            if approval.invalidated_at is not None:
                raise StaleAuthorityRepaired(replacement)
        raise Inaccessible

    existing_receipt = find_receipt(db, principal_key, DECISION_OPERATION, idempotency_key)
    if existing_receipt is not None:
        return _replay_decision_receipt(approval.id, ticket.id, existing_receipt, input_digest)

    require_decision(db, actor, approval_id, revision, ticket_version)

    now = datetime.now(UTC)
    if decision == "reject":
        approval.decision = "rejected"
        approval.reason = reason
        approval.decided_at = now
        ticket.status = "Rejected"
        ticket.version += 1
        ticket.updated_at = now
        db.add(
            TicketEvent(
                ticket_id=ticket.id,
                rev=ticket.current_rev,
                actor_id=actor.user_id,
                action="rejected",
                from_status="Pending approval",
                to_status="Rejected",
                public_note=reason,
                audit_details={
                    "approval_id": str(approval.id),
                    "outcome": "rejected",
                },
                correlation_id=correlation_id,
                occurred_at=now,
            )
        )
        result_code = "rejected"
    else:
        support_id: UUID | None = None
        support_changed = False
        if ticket.category == "equipment":
            support_id, support_changed = resolve_support_assignee(db, ticket)
            if support_id is None:
                raise InvalidInput("Support handoff blocked: no eligible Support User available")
        approval.decision = "approved"
        approval.reason = reason
        approval.decided_at = now
        ticket.status = "Approved"
        if support_id is not None:
            ticket.support_id = support_id
        ticket.version += 1
        ticket.updated_at = now
        events = [
            TicketEvent(
                ticket_id=ticket.id,
                rev=ticket.current_rev,
                actor_id=actor.user_id,
                action="approved",
                from_status="Pending approval",
                to_status="Approved",
                public_note="Request approved",
                audit_details={
                    "approval_id": str(approval.id),
                    "outcome": "approved",
                },
                correlation_id=correlation_id,
                occurred_at=now,
            )
        ]
        if support_id is not None and support_changed:
            events.append(
                TicketEvent(
                    ticket_id=ticket.id,
                    rev=ticket.current_rev,
                    actor_id=None,
                    action="assigned",
                    from_status="Approved",
                    to_status="Approved",
                    public_note="Assigned to IT Support",
                    audit_details={
                        "support_id": str(support_id),
                        "outcome": "assigned",
                    },
                    correlation_id=correlation_id,
                    occurred_at=now + timedelta(microseconds=1),
                )
            )
        db.add_all(events)
        result_code = "approved"

    snapshot = {
        "approval_id": str(approval.id),
        "ticket_id": str(ticket.id),
        "revision": ticket.current_rev,
        "ticket_version": ticket.version,
        "result_code": result_code,
    }
    record_receipt(
        db,
        principal_key=principal_key,
        operation=DECISION_OPERATION,
        idempotency_key=idempotency_key,
        input_digest=input_digest,
        resource_id=approval.id,
        http_status=200,
        response_snapshot=snapshot,
    )
    return DecisionResult(http_status=200, snapshot=snapshot, replayed=False)


def record_decision(
    engine: Engine,
    actor: Actor,
    *,
    approval_id: UUID,
    decision: str,
    revision: int,
    ticket_version: int,
    idempotency_key: str,
    reason: str | None = None,
    correlation_id: UUID | None = None,
) -> DecisionResult:
    """Validate authority and atomically record an approval or rejection decision."""
    if decision not in VALID_DECISIONS:
        raise InvalidInput("Decision must be approve or reject")
    if type(revision) is not int or revision < 1:
        raise InvalidInput("Revision must be a positive integer")
    if type(ticket_version) is not int or ticket_version < 1:
        raise InvalidInput("Ticket version must be a positive integer")
    cleaned_reason = _normalize_reason(decision, reason)
    try:
        validated_key = validate_idempotency_key(idempotency_key)
    except ValueError as exc:
        raise InvalidInput(str(exc)) from None
    if Role.APPROVER not in actor.roles:
        raise Inaccessible

    principal_key = user_principal(actor.user_id)
    input_digest = compute_input_digest(
        DECISION_OPERATION,
        {
            "approval_id": str(approval_id),
            "decision": decision,
            "revision": revision,
            "ticket_version": ticket_version,
            "reason": cleaned_reason,
        },
    )
    corr_id = correlation_id or uuid4()

    repaired = None
    try:
        with Session(engine) as db, db.begin():
            try:
                return _record_decision_tx(
                    db,
                    actor,
                    principal_key=principal_key,
                    approval_id=approval_id,
                    decision=decision,
                    revision=revision,
                    ticket_version=ticket_version,
                    reason=cleaned_reason,
                    idempotency_key=validated_key,
                    input_digest=input_digest,
                    correlation_id=corr_id,
                )
            except StaleAuthorityRepaired as repair:
                # Commit the route repair before returning 404 to the stale approver.
                repaired = repair
    except IntegrityError as exc:
        if is_receipt_conflict(exc):
            with Session(engine) as db, db.begin():
                ticket, approval = _lock_approval_scope(db, actor, approval_id)
                if not _has_current_authority(db, ticket, approval, actor.user_id):
                    raise Inaccessible from None
                winning = find_receipt(db, principal_key, DECISION_OPERATION, validated_key)
                if winning is None:
                    raise Conflict from None
                return _replay_decision_receipt(approval.id, ticket.id, winning, input_digest)
        raise

    if repaired:
        raise repaired
    raise AssertionError("Unreachable")
