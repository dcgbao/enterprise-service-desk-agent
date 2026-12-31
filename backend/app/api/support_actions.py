"""Support action command endpoint for assigned equipment and software tickets."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy.orm import Session

from app.api.auth import current_actor
from app.db.models import Ticket
from app.services.authorization import (
    Actor,
    Inaccessible,
    Role,
    active_role,
    support_tickets,
)
from app.services.fulfillment import execute_equipment_support_action
from app.services.intake import InvalidInput
from app.services.receipts import validate_idempotency_key
from app.services.reconciliation import FOLLOW_UP, support_follow_up
from app.services.support import execute_software_support_action

router = APIRouter(prefix="/api/tickets")


class SupportActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal[
        "start", "complete", "record_work", "resolve", "reconcile", "retry", "close_failed"
    ]
    revision: StrictInt = Field(ge=1)
    ticket_version: StrictInt = Field(ge=1)
    note: str | None = None


class SupportActionResponse(BaseModel):
    ticket_id: UUID
    approval_id: UUID | None = None
    revision: int
    ticket_version: int
    result_code: Literal[
        "in_progress",
        "fulfilled",
        "needs_attention",
        "reapproval_required",
        "work_recorded",
        "resolved",
        "failed",
    ]


def _require_idempotency_key(request: Request) -> str:
    headers = request.headers.getlist("idempotency-key")
    if len(headers) != 1:
        raise InvalidInput("Idempotency-Key header is required")
    try:
        return validate_idempotency_key(headers[0])
    except ValueError as exc:
        raise InvalidInput(str(exc)) from None


def _assigned_category(engine, actor: Actor, ticket_id: UUID) -> str:
    if Role.SUPPORT not in actor.roles:
        raise Inaccessible
    with Session(engine) as db:
        category = db.scalar(
            support_tickets(actor)
            .where(active_role(actor, Role.SUPPORT), Ticket.id == ticket_id)
            .with_only_columns(Ticket.category)
        )
    if category is None:
        raise Inaccessible
    return category


@router.post("/{ticket_id}/support-actions", response_model=SupportActionResponse)
def perform_support_action(
    ticket_id: UUID,
    body: SupportActionRequest,
    request: Request,
    actor: Annotated[Actor, Depends(current_actor)],
) -> JSONResponse:
    idempotency_key = _require_idempotency_key(request)
    correlation_id = getattr(request.state, "correlation_id", None)
    engine = request.app.state.database.engine

    follow_up = body.action in FOLLOW_UP and (
        body.action != "record_work" or _assigned_category(engine, actor, ticket_id) != "software"
    )
    if follow_up:
        result = support_follow_up(
            engine,
            actor,
            ticket_id=ticket_id,
            action=body.action,
            revision=body.revision,
            ticket_version=body.ticket_version,
            note=body.note,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )
    elif body.action in {"record_work", "resolve"}:
        result = execute_software_support_action(
            engine,
            actor,
            ticket_id=ticket_id,
            action=body.action,
            revision=body.revision,
            ticket_version=body.ticket_version,
            note=body.note,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )
    elif body.action == "complete":
        if body.note is not None:
            raise InvalidInput("Support note is not supported for equipment fulfillment actions")
        result = execute_equipment_support_action(
            engine,
            actor,
            ticket_id=ticket_id,
            action=body.action,
            revision=body.revision,
            ticket_version=body.ticket_version,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )
    else:
        category = _assigned_category(engine, actor, ticket_id)
        if category == "software":
            result = execute_software_support_action(
                engine,
                actor,
                ticket_id=ticket_id,
                action=body.action,
                revision=body.revision,
                ticket_version=body.ticket_version,
                note=body.note,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
            )
        else:
            if body.note is not None:
                raise InvalidInput(
                    "Support note is not supported for equipment fulfillment actions"
                )
            result = execute_equipment_support_action(
                engine,
                actor,
                ticket_id=ticket_id,
                action=body.action,
                revision=body.revision,
                ticket_version=body.ticket_version,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
            )

    if result.snapshot["result_code"] == "reapproval_required":
        request.app.state.recovery.handoff(result.snapshot["approval_id"], correlation_id)
    if body.action == "retry" and result.snapshot["result_code"] == "in_progress":
        request.app.state.recovery.recover_ticket(ticket_id, correlation_id)
    return JSONResponse(content=result.snapshot, status_code=result.http_status)
