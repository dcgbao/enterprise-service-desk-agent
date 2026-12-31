"""SQL-scoped ticket projections for requesters and assigned support."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.db.models import (
    Application,
    Asset,
    EquipmentAllocation,
    EquipmentItem,
    Revision,
    Ticket,
    TicketEvent,
)
from app.services.authorization import (
    Actor,
    Inaccessible,
    Role,
    active_role,
    can_revise,
    requester_tickets,
    support_actions,
    support_tickets,
)

TicketView = Literal["requester", "support"]


class TicketSummary(BaseModel):
    view: TicketView
    ticket_id: UUID
    category: Literal["software", "equipment", "access"]
    status: str
    revision: int
    ticket_version: int
    priority: Literal["P1", "P2", "P3", "P4"]
    response_due_at: datetime
    disposition_due_at: datetime
    updated_at: datetime
    allowed_actions: list[
        Literal[
            "start",
            "complete",
            "record_work",
            "resolve",
            "revise",
            "reconcile",
            "retry",
            "close_failed",
        ]
    ]


class TimelineEntry(BaseModel):
    occurred_at: datetime
    revision: int
    action: str
    from_status: str | None
    to_status: str | None
    public_note: str | None


class TicketDetail(TicketSummary):
    item_id: UUID | None
    item_name: str | None
    quantity: int | None
    justification: str | None
    app_id: UUID | None
    app_name: str | None
    level: str | None
    product: str | None
    symptoms: str | None
    environment: str | None
    attempted_steps: list[str]
    source_ids: list[str]
    timeline: list[TimelineEntry]
    allocated_asset_tags: list[str]


def _query(actor: Actor, view: TicketView):
    if view == "requester":
        predicate, role = requester_tickets, Role.REQUESTER
    else:
        predicate, role = support_tickets, Role.SUPPORT
    return (
        predicate(actor)
        .where(active_role(actor, role))
        .join(Revision, (Revision.ticket_id == Ticket.id) & (Revision.rev == Ticket.current_rev))
        .add_columns(Revision)
    )


def _summary(ticket: Ticket, revision: Revision, view: TicketView) -> TicketSummary:
    if view == "support":
        allowed = support_actions(ticket)
    else:
        allowed = ("revise",) if can_revise(ticket) else ()
    return TicketSummary(
        view=view,
        ticket_id=ticket.id,
        category=ticket.category,
        status=ticket.status,
        revision=ticket.current_rev,
        ticket_version=ticket.version,
        priority=revision.priority,
        response_due_at=revision.response_due_at,
        disposition_due_at=revision.disposition_due_at,
        updated_at=ticket.updated_at,
        allowed_actions=sorted(allowed),
    )


def list_tickets(engine: Engine, actor: Actor, view: TicketView) -> list[TicketSummary]:
    with Session(engine) as db:
        rows = db.execute(_query(actor, view).order_by(Ticket.updated_at.desc(), Ticket.id))
        return [_summary(ticket, revision, view) for ticket, revision in rows]


def get_ticket(
    engine: Engine, actor: Actor, ticket_id: UUID, view: TicketView | None
) -> TicketDetail:
    with Session(engine) as db:
        # Read scope, revision, timeline and allocation in one consistent database snapshot.
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        for selected_view in (view,) if view else ("requester", "support"):
            row = db.execute(
                _query(actor, selected_view)
                .outerjoin(EquipmentItem, EquipmentItem.id == Revision.item_id)
                .outerjoin(Application, Application.id == Revision.app_id)
                .add_columns(EquipmentItem.normalized_name, Application.name)
                .where(Ticket.id == ticket_id)
            ).one_or_none()
            if row:
                break
        else:
            raise Inaccessible

        ticket, revision, item_name, app_name = row
        timeline = db.execute(
            select(
                TicketEvent.occurred_at,
                TicketEvent.rev.label("revision"),
                TicketEvent.action,
                TicketEvent.from_status,
                TicketEvent.to_status,
                TicketEvent.public_note,
            )
            .where(TicketEvent.ticket_id == ticket.id)
            .order_by(TicketEvent.occurred_at, TicketEvent.id)
        ).mappings()
        asset_tags = db.scalars(
            select(Asset.asset_tag)
            .join(EquipmentAllocation, EquipmentAllocation.asset_id == Asset.id)
            .where(
                EquipmentAllocation.ticket_id == ticket.id,
                EquipmentAllocation.rev == ticket.current_rev,
            )
            .order_by(Asset.asset_tag)
        ).all()
        return TicketDetail(
            **_summary(ticket, revision, selected_view).model_dump(),
            item_id=revision.item_id,
            item_name=item_name,
            quantity=revision.quantity,
            justification=revision.justification,
            app_id=revision.app_id,
            app_name=app_name,
            level=revision.level,
            product=revision.product,
            symptoms=revision.symptoms,
            environment=revision.environment,
            attempted_steps=list(revision.attempted_steps or ()),
            source_ids=list(revision.source_ids or ()),
            timeline=[TimelineEntry.model_validate(event) for event in timeline],
            allocated_asset_tags=list(asset_tags),
        )
