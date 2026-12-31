"""Owner-scoped intake storage. No business transaction spans graph or model I/O."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    model_validator,
)
from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ai.contracts import normalized, valid_text
from app.ai.limits import Blocked, Turn
from app.ai.prompts import RequesterText
from app.db.models import (
    Conversation,
    IntakeDraft,
    IntakeTurn,
    Message,
    Ticket,
    User,
    UserRole,
)
from app.services.authorization import (
    Actor,
    Conflict,
    Inaccessible,
    Role,
    owned_conversations,
    requester_tickets,
)
from app.services.intake import DraftPhase, DraftSnapshot, save_draft_in_tx
from app.services.priority import preview_priority
from app.services.receipts import (
    compute_input_digest,
    find_receipt,
    is_receipt_conflict,
    record_receipt,
    require_matching_digest,
    user_principal,
)

ACCEPT = "conversation.accept"


class TurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, frozen=True)
    turn_id: UUID
    draft_version: StrictInt = Field(ge=0)
    phase: DraftPhase
    action: Literal["text", "clarification", "edit", "cancel", "resolution_feedback"] = "text"
    text: str | None = Field(default=None, max_length=4000, repr=False)
    resolved: StrictBool | None = None

    @model_validator(mode="after")
    def check_action(self) -> Self:
        if (self.action == "resolution_feedback") != (self.resolved is not None):
            raise ValueError("Invalid feedback")
        if self.action in {"resolution_feedback", "cancel"}:
            if self.text is not None:
                raise ValueError("Unexpected text")
        elif not valid_text(self.text, 4000):
            raise ValueError("Invalid text")
        return self


class ConversationInfo(BaseModel):
    conversation_id: UUID
    created_at: datetime


class DisplayMessage(BaseModel):
    turn_id: UUID
    sequence: int
    speaker: Literal["requester", "agent", "system"]
    text: str
    citations: list[str]


class Preview(BaseModel):
    category: Literal["equipment", "software", "access"] | None = None
    item: str | None = None
    quantity: int | None = None
    justification: str | None = None
    application_name: str | None = None
    level: str | None = None
    product: str | None = None
    symptoms: str | None = None
    environment: str | None = None
    reported_impact: str | None = None
    reported_urgency: str | None = None
    priority_evidence: str | None = None
    priority: str
    response_hours: int
    disposition_hours: int


class ConversationView(ConversationInfo):
    ticket_id: UUID | None = None
    draft_version: int
    phase: DraftPhase
    draft: Preview | None
    missing_fields: list[str]
    messages: list[DisplayMessage]
    allowed_actions: list[
        Literal[
            "text",
            "clarification",
            "edit",
            "cancel",
            "submit",
            "escalate",
            "resolution_feedback",
            "retry",
        ]
    ]
    outcome: str | None
    pending_input: TurnRequest | None = None


def _requester(db: Session, actor: Actor):
    if (
        Role.REQUESTER not in actor.roles
        or db.scalar(
            select(User.id)
            .join(UserRole)
            .where(User.id == actor.user_id, User.active, UserRole.role == Role.REQUESTER)
        )
        is None
    ):
        raise Inaccessible


def _owned(db, actor, cid, *, lock=False):
    db.connection().exec_driver_sql("SET LOCAL statement_timeout = 3000")
    _requester(db, actor)
    query = owned_conversations(actor).where(Conversation.id == cid)
    row = db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise Inaccessible
    return row


def _info(row):
    return ConversationInfo(conversation_id=row.id, created_at=row.created_at)


def create(engine, actor, key):
    principal = user_principal(actor.user_id)
    operation = "conversation.create"
    digest = compute_input_digest(operation, {})

    def replay(db):
        _requester(db, actor)
        receipt = find_receipt(db, principal, operation, key)
        if receipt:
            require_matching_digest(receipt, digest)
            return _info(_owned(db, actor, receipt.resource_id))
        return None

    try:
        with Session(engine) as db, db.begin():
            if existing := replay(db):
                return existing
            row = Conversation(requester_id=actor.user_id)
            db.add(row)
            db.flush()
            record_receipt(
                db,
                principal_key=principal,
                operation=operation,
                idempotency_key=key,
                input_digest=digest,
                resource_id=row.id,
                http_status=201,
                response_snapshot={"conversation_id": str(row.id)},
            )
            return _info(row)
    except IntegrityError as exc:
        if not is_receipt_conflict(exc):
            raise
        with Session(engine) as db:
            if existing := replay(db):
                return existing
        raise Conflict from None


def list_owned(engine, actor):
    with Session(engine) as db:
        _requester(db, actor)
        return [
            _info(row)
            for row in db.scalars(
                owned_conversations(actor).order_by(Conversation.created_at.desc(), Conversation.id)
            )
        ]


def _latest(db, cid, turn_id=None):
    query = select(IntakeDraft).where(IntakeDraft.conversation_id == cid)
    if turn_id:
        # Submission and an already-held entitlement append another version to a preview.
        row = db.get(IntakeTurn, (cid, turn_id))
        query = query.where(IntakeDraft.turn_id == turn_id)
        if row.outcome == "preview":
            query = query.where(IntakeDraft.phase == DraftPhase.READY_TO_SUBMIT)
        elif row.outcome == "escalation_offer":
            query = query.where(IntakeDraft.phase == DraftPhase.READY_TO_ESCALATE)
    draft = db.scalar(query.order_by(IntakeDraft.version.desc()).limit(1))
    return DraftSnapshot.from_orm(draft) if draft else None


def _pending(db, cid):
    return db.scalar(
        select(IntakeTurn.turn_id)
        .join(Message)
        .where(
            IntakeTurn.conversation_id == cid, IntakeTurn.outcome.is_(None), Message.position == 0
        )
        .limit(1)
    )


def preview(fields):
    policy = preview_priority(
        fields.get("reported_impact"),
        fields.get("reported_urgency"),
        fields.get("priority_evidence"),
    )
    return Preview.model_validate(
        {
            **fields,
            "priority": policy.priority.value,
            "response_hours": policy.response_target // timedelta(hours=1),
            "disposition_hours": policy.disposition_target // timedelta(hours=1),
        }
    )


def read(engine, actor, cid, turn_id=None):
    """Return the current conversation or the exact historical exchange on a replay."""
    with Session(engine) as db, db.begin():
        row = _owned(db, actor, cid, lock=True)
        draft = _latest(db, cid, turn_id)
        phase = draft.phase if draft else DraftPhase.COLLECTING
        query = select(Message).where(Message.conversation_id == cid)
        if turn_id:
            query = query.where(Message.turn_id == turn_id)
        messages = [
            DisplayMessage(
                turn_id=m.turn_id,
                sequence=m.sequence,
                speaker=m.speaker,
                text=m.display_text,
                citations=m.citations,
            )
            for m in db.scalars(query.order_by(Message.sequence))
        ]
        outcome = db.get(IntakeTurn, (cid, draft.turn_id)).outcome if draft else None
        pending = None if turn_id else _pending(db, cid)
        pending_input = None
        actions = []
        if pending:
            # Recover the original public input after a browser or process restart.
            saved = find_receipt(
                db, user_principal(actor.user_id), ACCEPT, f"{cid}/{pending}"
            ).response_snapshot
            code = saved["result_code"]
            if code in {"resolution_feedback_resolved", "resolution_feedback_unresolved"}:
                pending_input = TurnRequest(
                    turn_id=pending,
                    action="resolution_feedback",
                    draft_version=saved["version"],
                    phase=DraftPhase.COLLECTING,
                    resolved=code == "resolution_feedback_resolved",
                )
            elif code == "edit_escalate":
                pending_input = TurnRequest(
                    turn_id=pending,
                    action="edit",
                    draft_version=saved["version"],
                    phase=DraftPhase.READY_TO_ESCALATE,
                    text=messages[-1].text,
                )
            elif code == "cancel_escalate":
                pending_input = TurnRequest(
                    turn_id=pending,
                    action="cancel",
                    draft_version=saved["version"],
                    phase=DraftPhase.READY_TO_ESCALATE,
                )
            elif code == "cancel_submit":
                pending_input = TurnRequest(
                    turn_id=pending,
                    action="cancel",
                    draft_version=saved["version"],
                    phase=DraftPhase.READY_TO_SUBMIT,
                )
            else:
                pending_input = TurnRequest(
                    turn_id=pending,
                    action=code,
                    draft_version=saved["version"],
                    phase="ready_to_submit"
                    if saved["version"] != saved["draft_version"]
                    else "collecting",
                    text=None if code == "cancel" else messages[-1].text,
                )
            actions = ["retry"]
        elif phase == DraftPhase.COLLECTING:
            if draft and draft.validated_fields.get("_awaiting_resolution"):
                actions = ["resolution_feedback", "text", "clarification", "cancel"]
            else:
                actions = ["text", "clarification", "cancel"] if draft else ["text", "cancel"]
        elif phase == DraftPhase.READY_TO_SUBMIT:
            actions = ["submit", "edit", "cancel"]
        elif phase == DraftPhase.READY_TO_ESCALATE:
            actions = ["escalate", "edit", "cancel"]
        # An historical turn replay keeps the original exchange. Current detail links its ticket.
        ticket_id = (
            None
            if turn_id
            else db.scalar(
                requester_tickets(actor)
                .with_only_columns(Ticket.id)
                .where(Ticket.conversation_id == cid)
            )
        )
        return ConversationView(
            ticket_id=ticket_id,
            **_info(row).model_dump(),
            draft_version=draft.version if draft else 0,
            phase=phase,
            draft=preview(draft.validated_fields) if draft else None,
            missing_fields=list(draft.missing_fields) if draft else [],
            messages=messages,
            allowed_actions=actions,
            outcome=outcome,
            pending_input=pending_input,
        )


@dataclass(frozen=True)
class Work:
    turn: Turn
    request: TurnRequest
    draft: DraftSnapshot | None
    history: tuple[RequesterText, ...]
    replay: bool
    counters: dict

    @property
    def version(self):
        return self.draft.version if self.draft else 0


def _message(db, conversation, tid, position, text, citations=()):
    db.add(
        Message(
            conversation_id=conversation.id,
            turn_id=tid,
            position=position,
            sequence=conversation.next_sequence,
            speaker="requester" if position == 0 else "agent",
            display_text=text,
            citations=list(citations),
        )
    )
    conversation.next_sequence += 1


def _counters(row):
    return {
        "steps": row.graph_steps,
        "provider_attempts": row.provider_attempts,
        "retries_used": row.retries_used,
        "deadline_at": row.deadline_at.isoformat(),
    }


def admit(engine: Engine, turn: Turn, request: TurnRequest, deadline: datetime) -> Work:
    """Store each input once. The turn ID binds the complete original command."""
    cid, tid = turn.conversation_id, turn.turn_id
    principal, key = user_principal(turn.actor.user_id), f"{cid}/{tid}"
    digest = compute_input_digest(ACCEPT, request.model_dump(mode="json"))
    with Session(engine) as db, db.begin():
        conversation = _owned(db, turn.actor, cid, lock=True)
        draft = _latest(db, cid)
        version = draft.version if draft else 0
        phase = draft.phase if draft else DraftPhase.COLLECTING
        row = db.get(IntakeTurn, (cid, tid))
        if row:
            receipt = find_receipt(db, principal, ACCEPT, key)
            if not receipt:
                raise Conflict
            require_matching_digest(receipt, digest)
            if row.outcome is not None:
                return Work(turn, request, draft, (), True, _counters(row))
            if receipt.response_snapshot["draft_version"] != version:
                raise Conflict
        else:
            if (
                _pending(db, cid)
                or version != request.draft_version
                or phase != request.phase
                or phase
                not in {
                    DraftPhase.COLLECTING,
                    DraftPhase.READY_TO_SUBMIT,
                    DraftPhase.READY_TO_ESCALATE,
                }
            ):
                raise Conflict
            if request.action == "resolution_feedback":
                if (
                    phase != DraftPhase.COLLECTING
                    or draft is None
                    or not draft.validated_fields.get("_awaiting_resolution")
                ):
                    raise Conflict
            elif request.action != "cancel":
                ready_phase = phase in {DraftPhase.READY_TO_SUBMIT, DraftPhase.READY_TO_ESCALATE}
                if ready_phase != (request.action == "edit"):
                    raise Conflict
                if request.action == "clarification" and not draft:
                    raise Conflict
            row = IntakeTurn(conversation_id=cid, turn_id=tid, deadline_at=deadline)
            db.add(row)
            db.flush()
            if request.action == "resolution_feedback":
                requester_text = "Issue resolved" if request.resolved else "Issue not resolved"
            else:
                requester_text = request.text or "Cancel request"
            _message(db, conversation, tid, 0, requester_text)
            if phase in {DraftPhase.READY_TO_SUBMIT, DraftPhase.READY_TO_ESCALATE}:
                # Supersede the preview before checkpoint or provider I/O.
                draft = save_draft_in_tx(
                    db,
                    turn.actor,
                    conversation_id=cid,
                    turn_id=tid,
                    expected_version=version,
                    phase=DraftPhase.COLLECTING,
                    validated_fields=draft.validated_fields,
                    missing_fields=list(draft.missing_fields),
                    evidence_refs=(
                        list(draft.evidence_refs)
                        if phase == DraftPhase.READY_TO_ESCALATE and request.action == "edit"
                        else []
                    ),
                )
                version = draft.version
            if request.action == "resolution_feedback":
                result_code = (
                    "resolution_feedback_resolved"
                    if request.resolved
                    else "resolution_feedback_unresolved"
                )
            elif phase == DraftPhase.READY_TO_ESCALATE and request.action == "edit":
                result_code = "edit_escalate"
            elif phase == DraftPhase.READY_TO_ESCALATE and request.action == "cancel":
                result_code = "cancel_escalate"
            elif phase == DraftPhase.READY_TO_SUBMIT and request.action == "cancel":
                result_code = "cancel_submit"
            else:
                result_code = request.action
            record_receipt(
                db,
                principal_key=principal,
                operation=ACCEPT,
                idempotency_key=key,
                input_digest=digest,
                resource_id=cid,
                http_status=202,
                response_snapshot={
                    "turn_id": str(tid),
                    "draft_version": version,
                    "version": request.draft_version,
                    "result_code": result_code,
                },
            )
        earlier = db.scalars(
            select(Message)
            .where(
                Message.conversation_id == cid,
                Message.speaker == "requester",
                Message.turn_id != tid,
            )
            .order_by(Message.sequence.desc())
            .limit(64)
        ).all()
        history = tuple(RequesterText(m.turn_id, m.display_text) for m in reversed(earlier))
        return Work(turn, request, draft, history, False, _counters(row))


def step(engine, work, limit, count=1):
    """Reserve steps before execution. A restarted turn retains its original counters."""
    t = work.turn
    with Session(engine) as db, db.begin():
        _owned(db, t.actor, t.conversation_id)
        row = db.get(IntakeTurn, (t.conversation_id, t.turn_id), with_for_update=True)
        if not row or row.outcome is not None:
            raise Conflict
        if row.deadline_at <= datetime.now(UTC):
            raise Blocked("deadline")
        if row.graph_steps + count > limit:
            raise Blocked("step_limit")
        row.graph_steps += count
        return _counters(row)


def software_problem(fields: dict) -> tuple[str, str, str] | None:
    """Return the normalized problem identity that scopes software evidence."""
    if fields.get("category") != "software":
        return None
    values = [fields.get(key) for key in ("product", "symptoms", "environment")]
    if any(value is not None and not isinstance(value, str) for value in values):
        return None
    product, symptoms, environment = (normalized(value or "").casefold() for value in values)
    return (product, symptoms, environment) if product and symptoms else None


def finish(
    engine,
    work,
    *,
    phase,
    fields,
    gaps,
    answer,
    outcome,
    evidence_refs,
    citations=(),
    fallback=False,
):
    t = work.turn
    with Session(engine) as db, db.begin():
        conversation = _owned(db, t.actor, t.conversation_id, lock=True)
        row = db.get(IntakeTurn, (t.conversation_id, t.turn_id), with_for_update=True)
        if row.outcome is not None:
            return None
        if not fallback and row.deadline_at <= datetime.now(UTC):
            raise Blocked("deadline")
        draft = save_draft_in_tx(
            db,
            t.actor,
            conversation_id=t.conversation_id,
            turn_id=t.turn_id,
            expected_version=work.version,
            phase=phase,
            validated_fields=fields,
            missing_fields=gaps,
            evidence_refs=(
                evidence_refs
                if phase != DraftPhase.CLOSED and "intent" not in gaps and software_problem(fields)
                else []
            ),
        )
        _message(db, conversation, t.turn_id, 1, answer, citations=citations)
        row.outcome = outcome
        return draft.version
