"""Read-only, requester-scoped tools for catalog resources and related tickets."""

from collections.abc import Mapping
from datetime import UTC, datetime
from time import monotonic

from sqlalchemy import select

from app.ai.contracts import normalized
from app.ai.limits import Blocked, Turn, bound_statement
from app.db.models import (
    AccessGrant,
    AccessRule,
    Application,
    Asset,
    Conversation,
    EquipmentAllocation,
    EquipmentItem,
    IntakeTurn,
    Revision,
    Ticket,
    User,
)
from app.services.authorization import (
    Inaccessible,
    Role,
    active_role,
    department_access,
    owned_conversations,
    requester_tickets,
)

TERMINAL = ("Rejected", "Fulfilled", "Failed", "Resolved")
RELATED_LIMIT = 3
RESOURCE_LIMIT = 10


def requester_scope(db, turn: Turn, deadline: float) -> tuple[str, float]:
    """Check the authenticated requester, ownership and persisted turn before each tool."""
    bound_statement(db, deadline)
    actor = turn.actor
    row = db.execute(
        owned_conversations(actor)
        .select_from(Conversation)
        .join(User, User.id == Conversation.requester_id)
        .join(IntakeTurn, IntakeTurn.conversation_id == Conversation.id)
        .with_only_columns(User.department, IntakeTurn.deadline_at, IntakeTurn.outcome)
        .where(
            Conversation.id == turn.conversation_id,
            IntakeTurn.turn_id == turn.turn_id,
            active_role(actor, Role.REQUESTER),
        )
    ).one_or_none()
    if row is None:
        raise Inaccessible
    if row.outcome is not None:
        raise Blocked("turn_closed")
    remaining = (row.deadline_at - datetime.now(UTC)).total_seconds()
    expires = min(deadline, monotonic() + remaining)
    if expires <= monotonic():
        raise Blocked("deadline")
    return row.department, expires


def _key(value: str) -> str:
    return normalized(value).casefold()


def allows_lookup(category: str, kind: str) -> bool:
    return kind in {"assets", "grants"} or (
        kind == "catalog" and category in {"equipment", "access"}
    )


def lookup(db, turn: Turn, department: str, category: str, kind: str, name: str | None):
    """Yield permitted catalog choices or the requester's own allocations or grants."""
    if not allows_lookup(category, kind):
        raise Blocked("out_of_phase")

    def matches(label):
        return name is None or _key(label) == _key(name)

    if kind == "assets":
        choices = db.execute(
            select(EquipmentItem.normalized_name, Asset.asset_tag)
            .join(Asset, Asset.item_id == EquipmentItem.id)
            .join(EquipmentAllocation, EquipmentAllocation.asset_id == Asset.id)
            .where(EquipmentAllocation.requester_id == turn.actor.user_id)
            .order_by(EquipmentItem.normalized_name, Asset.asset_tag)
        )
        return [
            {"kind": "asset", "name": label, "asset_tag": tag, "level": None}
            for label, tag in choices
            if matches(label)
        ][:RESOURCE_LIMIT]

    if kind == "grants":
        choices = db.execute(
            select(Application.name, AccessGrant.level)
            .join(AccessGrant, AccessGrant.app_id == Application.id)
            .where(AccessGrant.requester_id == turn.actor.user_id)
            .order_by(Application.name, AccessGrant.level)
        )
        return [
            {"kind": "grant", "name": label, "asset_tag": None, "level": level}
            for label, level in choices
            if matches(label)
        ][:RESOURCE_LIMIT]

    if category == "equipment":
        choices = db.scalars(
            select(EquipmentItem.normalized_name)
            .where(EquipmentItem.active)
            .order_by(EquipmentItem.normalized_name)
        )
        return [
            {"kind": "equipment", "name": label, "asset_tag": None, "level": None}
            for label in choices
            if matches(label)
        ][:RESOURCE_LIMIT]

    choices = db.execute(
        select(Application.name, AccessRule.level)
        .join(AccessRule, AccessRule.app_id == Application.id)
        .where(Application.active, department_access(department))
        .order_by(Application.name, AccessRule.level)
    )
    return [
        {"kind": "application", "name": label, "asset_tag": None, "level": level}
        for label, level in choices
        if matches(label)
    ][:RESOURCE_LIMIT]


def related(db, turn: Turn, fields: Mapping, category: str):
    keys = {
        "software": ("product", "symptoms"),
        "equipment": ("item_id",),
        "access": ("app_id", "level"),
    }[category]
    if category != fields.get("category") or not all(fields.get(key) for key in keys):
        return []
    statement = (
        requester_tickets(turn.actor)
        .join(Revision, (Revision.ticket_id == Ticket.id) & (Revision.rev == Ticket.current_rev))
        .where(Ticket.category == category, Ticket.status.not_in(TERMINAL))
        .order_by(Ticket.updated_at.desc(), Ticket.id)
    )
    if category == "equipment":
        statement = statement.where(Revision.item_id == fields["item_id"])
    elif category == "access":
        statement = statement.where(
            Revision.app_id == fields["app_id"], Revision.level == fields["level"]
        )

    if category != "software":
        return db.execute(
            statement.with_only_columns(Ticket.id, Ticket.status).limit(RELATED_LIMIT)
        ).all()
    # Apply Unicode case folding after SQL has restricted the set to owned, matching-category rows.
    expected = tuple(_key(fields[key]) for key in keys)
    matches = []
    for ticket_id, status, product, symptoms in db.execute(
        statement.with_only_columns(Ticket.id, Ticket.status, Revision.product, Revision.symptoms)
    ):
        if (_key(product), _key(symptoms)) == expected:
            matches.append((ticket_id, status))
            if len(matches) == RELATED_LIMIT:
                break
    return matches
