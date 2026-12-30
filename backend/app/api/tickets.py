"""Ticket creation endpoint backed directly by persisted intake drafts."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
)

from app.api.approvals import ApprovalDetailResponse
from app.api.auth import current_actor
from app.services.approvals import get_ticket_approval
from app.services.authorization import Actor, Inaccessible
from app.services.intake import InvalidInput, confirm_and_create
from app.services.receipts import validate_idempotency_key
from app.services.ticket_views import (
    TicketDetail,
    TicketSummary,
    TicketView,
    get_ticket,
    list_tickets,
)

router = APIRouter(prefix="/api/tickets")


class ConfirmTicketRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: UUID
    draft_version: StrictInt = Field(ge=1)
    confirmed: StrictBool
    intent: Literal["submit", "escalate"] | None = None

    @field_validator("confirmed")
    @classmethod
    def require_confirmed(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


class ConfirmTicketResponse(BaseModel):
    ticket_id: UUID | None = None
    approval_id: UUID | None = None
    conversation_id: UUID
    draft_version: int
    revision: int | None = None
    ticket_version: int | None = None
    result_code: Literal["created", "already_held"]


def _require_idempotency_key(request: Request) -> str:
    headers = request.headers.getlist("idempotency-key")
    if len(headers) != 1:
        raise InvalidInput("Idempotency-Key header is required")
    try:
        return validate_idempotency_key(headers[0])
    except ValueError as exc:
        raise InvalidInput(str(exc)) from None


@router.get("")
def ticket_list(
    request: Request,
    actor: Annotated[Actor, Depends(current_actor)],
    view: TicketView = "requester",
) -> list[TicketSummary]:
    return list_tickets(request.app.state.database.engine, actor, view)


@router.get("/{ticket_id}")
def ticket_detail(
    ticket_id: UUID,
    request: Request,
    actor: Annotated[Actor, Depends(current_actor)],
    view: Literal["requester", "support", "approval"] | None = None,
) -> TicketDetail | ApprovalDetailResponse:
    engine = request.app.state.database.engine
    if view != "approval":
        try:
            return get_ticket(engine, actor, ticket_id, view)
        except Inaccessible:
            if view is not None:
                raise
    return ApprovalDetailResponse.from_view(get_ticket_approval(engine, actor, ticket_id))


@router.post("", response_model=ConfirmTicketResponse)
def create_ticket(
    body: ConfirmTicketRequest,
    request: Request,
    actor: Annotated[Actor, Depends(current_actor)],
) -> JSONResponse:
    idempotency_key = _require_idempotency_key(request)
    correlation_id = getattr(request.state, "correlation_id", None)
    result = confirm_and_create(
        request.app.state.database.engine,
        actor,
        conversation_id=body.conversation_id,
        draft_version=body.draft_version,
        idempotency_key=idempotency_key,
        confirmed=body.confirmed,
        intent=body.intent,
        correlation_id=correlation_id,
    )
    if result.snapshot.get("approval_id"):
        request.app.state.recovery.handoff(result.snapshot["approval_id"], correlation_id)
    return JSONResponse(content=result.snapshot, status_code=result.http_status)
