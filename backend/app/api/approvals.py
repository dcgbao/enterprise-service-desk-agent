"""Approval queue read routes and approval decision command endpoint."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from app.api.auth import current_actor
from app.services.approvals import (
    MAX_REASON_LENGTH,
    ApprovalView,
    StaleAuthorityRepaired,
    get_assigned_approval,
    list_assigned_approvals,
    record_decision,
)
from app.services.authorization import Actor
from app.services.intake import InvalidInput
from app.services.receipts import validate_idempotency_key

router = APIRouter(prefix="/api/approvals")


class ApprovalDetailResponse(BaseModel):
    approval_id: UUID
    ticket_id: UUID
    category: Literal["equipment", "access"]
    revision: int
    current_rev: int
    ticket_version: int
    ticket_status: str
    decision: Literal["pending", "approved", "rejected"]
    decision_reason: str | None = None
    decided_at: datetime | None = None
    invalidated_at: datetime | None = None
    requester_id: UUID
    requester_display_name: str
    priority: str
    response_due_at: datetime
    disposition_due_at: datetime
    justification: str
    item_id: UUID | None = None
    item_name: str | None = None
    quantity: int | None = None
    app_id: UUID | None = None
    app_name: str | None = None
    level: str | None = None
    allowed_actions: list[Literal["approve", "reject"]]

    @classmethod
    def from_view(cls, view: ApprovalView) -> "ApprovalDetailResponse":
        return cls(
            approval_id=view.approval_id,
            ticket_id=view.ticket_id,
            category=view.category,
            revision=view.revision,
            current_rev=view.current_rev,
            ticket_version=view.ticket_version,
            ticket_status=view.ticket_status,
            decision=view.decision,
            decision_reason=view.decision_reason,
            decided_at=view.decided_at,
            invalidated_at=view.invalidated_at,
            requester_id=view.requester_id,
            requester_display_name=view.requester_display_name,
            priority=view.priority,
            response_due_at=view.response_due_at,
            disposition_due_at=view.disposition_due_at,
            justification=view.justification,
            item_id=view.item_id,
            item_name=view.item_name,
            quantity=view.quantity,
            app_id=view.app_id,
            app_name=view.app_name,
            level=view.level,
            allowed_actions=list(view.allowed_actions),
        )


class ApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]
    revision: StrictInt = Field(ge=1)
    ticket_version: StrictInt = Field(ge=1)
    reason: str | None = Field(default=None, max_length=MAX_REASON_LENGTH)

    @model_validator(mode="after")
    def validate_reason(self) -> "ApprovalDecisionRequest":
        if self.reason is not None and "\x00" in self.reason:
            raise ValueError("Reason contains invalid characters")
        if self.decision == "reject" and (self.reason is None or not self.reason.strip()):
            raise ValueError("Rejection requires a non-empty reason")
        return self


class ApprovalDecisionResponse(BaseModel):
    approval_id: UUID
    ticket_id: UUID
    revision: int
    ticket_version: int
    result_code: Literal["approved", "rejected"]


def _require_idempotency_key(request: Request) -> str:
    headers = request.headers.getlist("idempotency-key")
    if len(headers) != 1:
        raise InvalidInput("Idempotency-Key header is required")
    try:
        return validate_idempotency_key(headers[0])
    except ValueError as exc:
        raise InvalidInput(str(exc)) from None


@router.get("", response_model=list[ApprovalDetailResponse])
def list_approvals(
    request: Request,
    actor: Annotated[Actor, Depends(current_actor)],
) -> list[ApprovalDetailResponse]:
    views = list_assigned_approvals(request.app.state.database.engine, actor)
    return [ApprovalDetailResponse.from_view(view) for view in views]


@router.get("/{approval_id}", response_model=ApprovalDetailResponse)
def get_approval(
    approval_id: UUID,
    request: Request,
    actor: Annotated[Actor, Depends(current_actor)],
) -> ApprovalDetailResponse:
    view = get_assigned_approval(request.app.state.database.engine, actor, approval_id)
    return ApprovalDetailResponse.from_view(view)


@router.post("/{approval_id}/decision", response_model=ApprovalDecisionResponse)
def decide_approval(
    approval_id: UUID,
    body: ApprovalDecisionRequest,
    request: Request,
    actor: Annotated[Actor, Depends(current_actor)],
) -> JSONResponse:
    idempotency_key = _require_idempotency_key(request)
    correlation_id = getattr(request.state, "correlation_id", None)
    try:
        result = record_decision(
            request.app.state.database.engine,
            actor,
            approval_id=approval_id,
            decision=body.decision,
            revision=body.revision,
            ticket_version=body.ticket_version,
            reason=body.reason,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )
    except StaleAuthorityRepaired as repair:
        if repair.replacement:
            request.app.state.recovery.handoff(repair.replacement, correlation_id)
        raise
    if result.snapshot.get("approval_id"):
        request.app.state.recovery.handoff(result.snapshot["approval_id"], correlation_id)
    return JSONResponse(content=result.snapshot, status_code=result.http_status)
