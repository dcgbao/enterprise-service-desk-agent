"""Requester-only display projections and synchronous turns."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from app.ai.limits import Turn
from app.ai.runtime import Busy, UnsafeTracing
from app.api.auth import current_actor
from app.services import conversations
from app.services.authorization import Actor
from app.services.conversations import ConversationInfo, ConversationView, TurnRequest
from app.services.intake import InvalidInput
from app.services.receipts import validate_idempotency_key


def _no_query(request: Request):
    if request.query_params:
        raise InvalidInput()


router = APIRouter(prefix="/api/conversations", dependencies=[Depends(_no_query)])
Requester = Annotated[Actor, Depends(current_actor)]


class CreateConversation(BaseModel):
    model_config = ConfigDict(extra="forbid")


@router.post("", status_code=201)
def create_conversation(
    request: Request, actor: Requester, body: CreateConversation | None = None
) -> ConversationInfo:
    keys = request.headers.getlist("idempotency-key")
    try:
        key = validate_idempotency_key(keys[0] if len(keys) == 1 else None)
    except ValueError:
        raise InvalidInput("Idempotency-Key header is required") from None
    return conversations.create(request.app.state.database.engine, actor, key)


@router.get("")
def list_conversations(request: Request, actor: Requester) -> list[ConversationInfo]:
    return conversations.list_owned(request.app.state.database.engine, actor)


@router.get("/{conversation_id}")
def detail(conversation_id: UUID, request: Request, actor: Requester) -> ConversationView:
    return conversations.read(request.app.state.database.engine, actor, conversation_id)


@router.post("/{conversation_id}/turns")
def turn(
    conversation_id: UUID, body: TurnRequest, request: Request, actor: Requester
) -> ConversationView:
    command = Turn(actor, conversation_id, body.turn_id, request.state.correlation_id)
    runtime = request.app.state.intake
    settings = runtime.model.settings
    if settings and body.text and len(body.text) > settings.message_chars:
        raise InvalidInput("Message is too long")
    try:
        return runtime.run(command, body)
    except Busy:
        raise HTTPException(429, "Intake capacity reached. Retry shortly.") from None
    except (UnsafeTracing, TimeoutError):
        raise HTTPException(503, "Intake unavailable") from None
