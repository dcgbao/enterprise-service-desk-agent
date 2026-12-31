"""Authorization predicates only. Callers retain transaction and transition control."""

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.orm import Session, aliased

from app.db.models import (
    AccessRule,
    Application,
    Approval,
    Conversation,
    Revision,
    Ticket,
    User,
    UserRole,
)


class Role(StrEnum):
    REQUESTER = "requester"
    SUPPORT = "support"
    APPROVER = "approver"


@dataclass(frozen=True)
class Actor:
    user_id: UUID
    display_name: str
    roles: frozenset[Role]


class Inaccessible(Exception):
    """Missing and out-of-scope IDs have the same public response."""


class Conflict(Exception):
    """The authorized record no longer matches the requested operation."""


def active_role(actor: Actor, role: Role):
    account = aliased(User)
    return exists(
        select(account.id)
        .join(UserRole, UserRole.user_id == account.id)
        .where(account.id == actor.user_id, account.active, UserRole.role == role)
    )


def owned_conversations(actor: Actor):
    return select(Conversation).where(
        Role.REQUESTER in actor.roles, Conversation.requester_id == actor.user_id
    )


def requester_tickets(actor: Actor):
    return select(Ticket).where(Role.REQUESTER in actor.roles, Ticket.requester_id == actor.user_id)


def support_tickets(actor: Actor):
    return select(Ticket).where(
        Role.SUPPORT in actor.roles,
        Ticket.support_id == actor.user_id,
        Ticket.requester_id != actor.user_id,
    )


def department_access(department: str):
    """Scope access levels to the requester's current department."""
    return AccessRule.department == department


def assigned_approvals(actor: Actor):
    """Only pending assignments under the current revision's actual authority."""
    return (
        select(Approval)
        .join(Ticket, Ticket.id == Approval.ticket_id)
        .join(Revision, and_(Revision.ticket_id == Ticket.id, Revision.rev == Ticket.current_rev))
        .join(User, User.id == Ticket.requester_id)
        .outerjoin(Application, Application.id == Revision.app_id)
        .where(
            Role.APPROVER in actor.roles,
            Approval.approver_id == actor.user_id,
            Ticket.requester_id != actor.user_id,
            Approval.invalidated_at.is_(None),
            Approval.decision == "pending",
            Approval.rev == Ticket.current_rev,
            Ticket.status == "Pending approval",
            or_(
                and_(Ticket.category == "equipment", User.manager_id == actor.user_id),
                and_(
                    Ticket.category == "access",
                    Application.owner_id == actor.user_id,
                    Application.active,
                ),
            ),
        )
    )


def require_version(ticket: Ticket, revision: int, version: int) -> None:
    if (ticket.current_rev, ticket.version) != (revision, version):
        raise Conflict


def require_decision(
    db: Session, actor: Actor, approval_id: UUID, revision: int, version: int
) -> None:
    """Guard a new decision in the caller's transaction, after any receipt replay.

    Lock the ticket first, then the approval, then share-lock the actor, role and
    authority records. The caller must use this same Session and transaction for
    the mutation and receipt, with no intervening commit or external work.
    """
    if Role.APPROVER not in actor.roles:
        raise Inaccessible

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

    # The request's actor snapshot can predate a role or authority change.
    eligible = db.scalar(
        select(User.id)
        .join(UserRole, UserRole.user_id == User.id)
        .where(User.id == actor.user_id, User.active, UserRole.role == Role.APPROVER)
        .with_for_update(read=True)
    )
    if eligible is None:
        raise Inaccessible
    if ticket.category == "equipment":
        authority = (
            select(User.id)
            .where(User.id == ticket.requester_id, User.manager_id == actor.user_id)
            .with_for_update(read=True)
        )
    elif ticket.category == "access":
        # Authority belongs to the application named in this immutable revision.
        authority = (
            select(Application.id)
            .join(Revision, Revision.app_id == Application.id)
            .where(
                Revision.ticket_id == ticket.id,
                Revision.rev == approval.rev,
                Application.owner_id == actor.user_id,
                Application.active,
            )
            .with_for_update(read=True, of=Application)
        )
    else:
        raise Inaccessible
    if db.scalar(authority) is None:
        raise Inaccessible

    require_version(ticket, revision, version)
    if (
        approval.rev != ticket.current_rev
        or approval.invalidated_at is not None
        or approval.decision != "pending"
        or ticket.status != "Pending approval"
    ):
        raise Conflict


def can_revise(ticket: Ticket) -> bool:
    return (
        ticket.category in {"equipment", "access"}
        and ticket.status in {"Pending approval", "Approved", "Needs attention"}
        and ticket.fulfillment_started_at is None
    )


def require_revision(actor: Actor, ticket: Ticket, revision: int, version: int) -> None:
    if Role.REQUESTER not in actor.roles or ticket.requester_id != actor.user_id:
        raise Inaccessible
    require_version(ticket, revision, version)
    if not can_revise(ticket):
        raise Conflict


_SUPPORT_ACTIONS = {
    ("software", "Open"): {"start"},
    ("software", "In progress"): {"record_work", "resolve"},
    ("equipment", "Approved"): {"start"},
    ("equipment", "In progress"): {"complete"},
    ("equipment", "Needs attention"): {"record_work", "reconcile", "retry", "close_failed"},
    ("access", "Needs attention"): {"record_work", "reconcile", "retry", "close_failed"},
}


def support_actions(ticket: Ticket) -> frozenset[str]:
    return frozenset(_SUPPORT_ACTIONS.get((ticket.category, ticket.status), ()))


def require_support_action(
    actor: Actor, ticket: Ticket, action: str, revision: int, version: int
) -> None:
    if (
        Role.SUPPORT not in actor.roles
        or ticket.support_id != actor.user_id
        or ticket.requester_id == actor.user_id
    ):
        raise Inaccessible
    require_version(ticket, revision, version)
    if action not in support_actions(ticket):
        raise Conflict
