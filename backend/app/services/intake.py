"""Authoritative PostgreSQL-backed draft persistence and versioned ticket confirmation."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    AccessGrant,
    AccessRule,
    Application,
    Approval,
    CommandReceipt,
    Conversation,
    EquipmentItem,
    IntakeDraft,
    IntakeTurn,
    Revision,
    Ticket,
    TicketEvent,
    User,
    UserRole,
)
from app.services.authorization import Actor, Conflict, Inaccessible, Role
from app.services.priority import calculate_priority
from app.services.receipts import (
    compute_input_digest,
    find_receipt,
    is_receipt_conflict,
    is_unique_violation,
    record_receipt,
    require_matching_digest,
    user_principal,
    validate_idempotency_key,
)

CONFIRM_OPERATION = "ticket.confirm_and_create"

MAX_TEXT_LENGTH = 4000
MAX_PRODUCT_LENGTH = 256
MAX_ENVIRONMENT_LENGTH = 1000
MAX_LIST_ITEMS = 50
VALID_ACCESS_LEVELS = frozenset({"read_only", "edit"})
VALID_INTENTS = frozenset({"submit", "escalate"})


class InvalidInput(Exception):
    """Domain validation or routing failure that must return HTTP 422 with a safe message."""

    def __init__(self, detail: str = "Invalid request"):
        super().__init__(detail)
        self.detail = detail


class DraftPhase(StrEnum):
    COLLECTING = "collecting"
    READY_TO_SUBMIT = "ready_to_submit"
    READY_TO_ESCALATE = "ready_to_escalate"
    SUBMITTED = "submitted"
    CLOSED = "closed"


class Category(StrEnum):
    SOFTWARE = "software"
    EQUIPMENT = "equipment"
    ACCESS = "access"


_WRITABLE_DRAFT_PHASES = frozenset(
    {
        DraftPhase.COLLECTING,
        DraftPhase.READY_TO_SUBMIT,
        DraftPhase.READY_TO_ESCALATE,
        DraftPhase.CLOSED,
    }
)


@dataclass(frozen=True)
class DraftSnapshot:
    conversation_id: UUID
    version: int
    phase: DraftPhase
    validated_fields: dict[str, Any]
    missing_fields: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    turn_id: UUID
    created_at: datetime

    @classmethod
    def from_orm(cls, draft: IntakeDraft) -> "DraftSnapshot":
        return cls(
            conversation_id=draft.conversation_id,
            version=draft.version,
            phase=DraftPhase(draft.phase),
            validated_fields=dict(draft.validated_fields),
            missing_fields=tuple(draft.missing_fields),
            evidence_refs=tuple(draft.evidence_refs),
            turn_id=draft.turn_id,
            created_at=draft.created_at,
        )


@dataclass(frozen=True)
class ConfirmationResult:
    http_status: int
    snapshot: dict[str, Any]
    replayed: bool


def _require_string_list(value: Any, *, field_name: str, allow_empty: bool = True) -> list[str]:
    if not isinstance(value, list):
        raise InvalidInput(f"{field_name} must be a list of text items")
    if len(value) > MAX_LIST_ITEMS:
        raise InvalidInput(f"{field_name} exceeds maximum item count")
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise InvalidInput(f"{field_name} must contain only text items")
        text = item.strip()
        if not text:
            raise InvalidInput(f"{field_name} must not contain blank items")
        if len(text) > MAX_TEXT_LENGTH:
            raise InvalidInput(f"{field_name} item exceeds maximum length")
        cleaned.append(text)
    if not allow_empty and not cleaned:
        raise InvalidInput(f"{field_name} must not be empty")
    return cleaned


def _require_nonblank_str(value: Any, *, detail: str, max_length: int = MAX_TEXT_LENGTH) -> str:
    if not isinstance(value, str):
        raise InvalidInput(detail)
    cleaned = value.strip()
    if not cleaned:
        raise InvalidInput(detail)
    if len(cleaned) > max_length:
        raise InvalidInput(f"{detail} (exceeds maximum length)")
    return cleaned


def _parse_optional_str(value: Any, *, detail: str, max_length: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidInput(detail)
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_length:
        raise InvalidInput(detail)
    return cleaned


def _parse_uuid(value: Any, *, detail: str) -> UUID:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            pass
    raise InvalidInput(detail)


def validate_quantity(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= 5:
        raise InvalidInput("Quantity must be an integer between 1 and 5")
    return value


def _lock_owned_conversation(db: Session, actor: Actor, conversation_id: UUID) -> Conversation:
    conversation = db.scalar(
        select(Conversation)
        .where(Conversation.id == conversation_id, Conversation.requester_id == actor.user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if conversation is None:
        raise Inaccessible
    return conversation


def _lock_active_requester(db: Session, actor: Actor) -> User:
    requester = db.scalar(
        select(User)
        .join(UserRole, UserRole.user_id == User.id)
        .where(User.id == actor.user_id, User.active, UserRole.role == Role.REQUESTER)
        .with_for_update(read=True)
    )
    if requester is None:
        raise Inaccessible
    return requester


def _lock_eligible_approver(db: Session, candidate_id: UUID | None, requester_id: UUID, label: str) -> UUID:
    if candidate_id is None:
        raise InvalidInput(f"Approval routing blocked: no {label} configured")
    if candidate_id == requester_id:
        raise InvalidInput("Approval routing blocked: self-approval is prohibited")
    approver_id = db.scalar(
        select(User.id)
        .join(UserRole, UserRole.user_id == User.id)
        .where(User.id == candidate_id, User.active, UserRole.role == Role.APPROVER)
        .with_for_update(read=True)
    )
    if approver_id is None:
        raise InvalidInput(f"Approval routing blocked: {label} is not an eligible Approver")
    return approver_id


def _normalize_json_value(value: Any) -> Any:
    if isinstance(value, UUID):
        return str(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise InvalidInput("Validated fields must contain valid JSON values")
        return value
    if isinstance(value, list):
        return [_normalize_json_value(item) for item in value]
    if isinstance(value, dict):
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise InvalidInput("Validated fields keys must be text")
            normalized[key] = _normalize_json_value(item)
        return normalized
    raise InvalidInput("Validated fields must contain valid JSON values")


def _normalize_validated_fields(validated_fields: Any) -> dict[str, Any]:
    if not isinstance(validated_fields, dict):
        raise InvalidInput("Validated fields must be an object")
    normalized = _normalize_json_value(validated_fields)
    # Confirm strict JSON serialization compatibility before persistence.
    json.dumps(normalized, allow_nan=False)
    return normalized


def save_draft_in_tx(
    db: Session,
    actor: Actor,
    *,
    conversation_id: UUID,
    turn_id: UUID,
    expected_version: int | None,
    phase: DraftPhase | str,
    validated_fields: dict[str, Any],
    missing_fields: list[str] | None = None,
    evidence_refs: list[str] | None = None,
) -> DraftSnapshot:
    """Append a new versioned intake draft inside an existing transaction."""
    if Role.REQUESTER not in actor.roles:
        raise Inaccessible
    try:
        parsed_phase = DraftPhase(phase)
    except ValueError:
        raise InvalidInput("Invalid draft phase") from None
    if parsed_phase not in _WRITABLE_DRAFT_PHASES:
        raise InvalidInput("Draft phase cannot be written directly")
    normalized_fields = _normalize_validated_fields(validated_fields)
    if expected_version is not None and (type(expected_version) is not int or expected_version < 0):
        raise InvalidInput("Expected version must be a non-negative integer")

    cleaned_missing = _require_string_list(
        [] if missing_fields is None else missing_fields, field_name="missing_fields"
    )
    cleaned_evidence = _require_string_list(
        [] if evidence_refs is None else evidence_refs, field_name="evidence_refs"
    )

    if parsed_phase in {DraftPhase.READY_TO_SUBMIT, DraftPhase.READY_TO_ESCALATE}:
        if cleaned_missing:
            raise InvalidInput("Ready drafts cannot have missing fields")
        try:
            category = Category(normalized_fields.get("category"))
        except ValueError:
            raise InvalidInput("Ready draft category is missing or unsupported") from None
        expected_phase = (
            DraftPhase.READY_TO_ESCALATE
            if category == Category.SOFTWARE
            else DraftPhase.READY_TO_SUBMIT
        )
        if parsed_phase != expected_phase:
            raise InvalidInput("Draft phase is incompatible with request category")

    _lock_owned_conversation(db, actor, conversation_id)
    _lock_active_requester(db, actor)

    turn = db.get(IntakeTurn, (conversation_id, turn_id))
    if turn is None:
        raise InvalidInput("Unknown intake turn for conversation")

    if db.scalar(select(Ticket.id).where(Ticket.conversation_id == conversation_id)) is not None:
        raise Conflict

    latest = db.scalar(
        select(IntakeDraft)
        .where(IntakeDraft.conversation_id == conversation_id)
        .order_by(IntakeDraft.version.desc())
        .limit(1)
    )
    if latest is None:
        if expected_version not in (None, 0):
            raise Conflict
        next_version = 1
    else:
        if latest.phase in {DraftPhase.SUBMITTED, DraftPhase.CLOSED}:
            raise Conflict
        if expected_version != latest.version:
            raise Conflict
        next_version = latest.version + 1

    draft = IntakeDraft(
        conversation_id=conversation_id,
        version=next_version,
        phase=parsed_phase.value,
        validated_fields=normalized_fields,
        missing_fields=cleaned_missing,
        evidence_refs=cleaned_evidence,
        turn_id=turn_id,
    )
    db.add(draft)
    db.flush()
    return DraftSnapshot.from_orm(draft)


def save_draft(
    engine: Engine,
    actor: Actor,
    *,
    conversation_id: UUID,
    turn_id: UUID,
    expected_version: int | None,
    phase: DraftPhase | str,
    validated_fields: dict[str, Any],
    missing_fields: list[str] | None = None,
    evidence_refs: list[str] | None = None,
) -> DraftSnapshot:
    """Persist a new versioned preview draft atomically under the conversation lock."""
    with Session(engine) as db, db.begin():
        return save_draft_in_tx(
            db,
            actor,
            conversation_id=conversation_id,
            turn_id=turn_id,
            expected_version=expected_version,
            phase=phase,
            validated_fields=validated_fields,
            missing_fields=missing_fields,
            evidence_refs=evidence_refs,
        )


def get_latest_draft(engine: Engine, actor: Actor, conversation_id: UUID) -> DraftSnapshot | None:
    """Load the latest persisted draft for the owning Requester."""
    if Role.REQUESTER not in actor.roles:
        raise Inaccessible
    with Session(engine) as db:
        owner_id = db.scalar(
            select(Conversation.requester_id).where(
                Conversation.id == conversation_id, Conversation.requester_id == actor.user_id
            )
        )
        if owner_id is None:
            raise Inaccessible
        active_requester = db.scalar(
            select(User.id)
            .join(UserRole, UserRole.user_id == User.id)
            .where(User.id == actor.user_id, User.active, UserRole.role == Role.REQUESTER)
        )
        if active_requester is None:
            raise Inaccessible
        draft = db.scalar(
            select(IntakeDraft)
            .where(IntakeDraft.conversation_id == conversation_id)
            .order_by(IntakeDraft.version.desc())
            .limit(1)
        )
        return DraftSnapshot.from_orm(draft) if draft is not None else None


def _replay_confirmation_receipt(
    db: Session,
    actor: Actor,
    conversation_id: UUID,
    receipt: CommandReceipt,
    expected_digest: str,
) -> ConfirmationResult:
    require_matching_digest(receipt, expected_digest)
    snapshot = dict(receipt.response_snapshot)
    if snapshot.get("conversation_id") != str(conversation_id):
        raise Conflict
    ticket_id_raw = snapshot.get("ticket_id")
    if ticket_id_raw is not None:
        ticket_id = _parse_uuid(ticket_id_raw, detail="Invalid ticket reference")
        owned_ticket = db.scalar(
            select(Ticket.id).where(Ticket.id == ticket_id, Ticket.requester_id == actor.user_id)
        )
        if owned_ticket is None:
            raise Inaccessible
    return ConfirmationResult(http_status=receipt.http_status, snapshot=snapshot, replayed=True)


def _recover_competing_receipt(
    db: Session,
    actor: Actor,
    *,
    principal_key: str,
    conversation_id: UUID,
    idempotency_key: str,
    input_digest: str,
) -> ConfirmationResult:
    _lock_owned_conversation(db, actor, conversation_id)
    _lock_active_requester(db, actor)
    receipt = find_receipt(db, principal_key, CONFIRM_OPERATION, idempotency_key)
    if receipt is None:
        raise Conflict
    return _replay_confirmation_receipt(db, actor, conversation_id, receipt, input_digest)


def validate_request_details(db: Session, requester: User, category: Category, fields: dict):
    """Validate the editable request details and lock their catalog and policy rows."""
    justification = _require_nonblank_str(
        fields.get("justification"), detail="Business justification is required"
    )
    if category == Category.EQUIPMENT:
        item_id = _parse_uuid(fields.get("item_id"), detail="Valid equipment item is required")
        quantity = validate_quantity(fields.get("quantity"))
        item = db.scalar(
            select(EquipmentItem.id)
            .where(EquipmentItem.id == item_id, EquipmentItem.active)
            .with_for_update(read=True)
        )
        if item is None:
            raise InvalidInput("Selected equipment item is not active")
        return {
            "item_id": item_id,
            "quantity": quantity,
            "justification": justification,
        }, requester.manager_id

    app_id = _parse_uuid(fields.get("app_id"), detail="Valid application is required")
    level = fields.get("level")
    if not isinstance(level, str) or level not in VALID_ACCESS_LEVELS:
        raise InvalidInput("Valid access level is required")
    application = db.scalar(
        select(Application)
        .where(
            Application.id == app_id,
            Application.active,
        )
        .with_for_update(read=True)
    )
    if application is None:
        raise InvalidInput("Selected application is not active")
    rule = db.scalar(
        select(AccessRule.app_id)
        .where(
            AccessRule.app_id == app_id,
            AccessRule.level == level,
            AccessRule.department == requester.department,
        )
        .with_for_update(read=True)
    )
    if rule is None:
        raise InvalidInput("Requested access level is not permitted for your department")
    return {"app_id": app_id, "level": level, "justification": justification}, application.owner_id


def _confirm_and_create_tx(
    db: Session,
    actor: Actor,
    *,
    principal_key: str,
    conversation_id: UUID,
    draft_version: int,
    idempotency_key: str,
    input_digest: str,
    intent: str | None,
    correlation_id: UUID,
) -> ConfirmationResult:
    _lock_owned_conversation(db, actor, conversation_id)
    requester = _lock_active_requester(db, actor)

    existing_receipt = find_receipt(db, principal_key, CONFIRM_OPERATION, idempotency_key)
    if existing_receipt is not None:
        return _replay_confirmation_receipt(
            db, actor, conversation_id, existing_receipt, input_digest
        )

    if db.scalar(select(Ticket.id).where(Ticket.conversation_id == conversation_id)) is not None:
        raise Conflict

    latest_draft = db.scalar(
        select(IntakeDraft)
        .where(IntakeDraft.conversation_id == conversation_id)
        .order_by(IntakeDraft.version.desc())
        .limit(1)
    )
    if latest_draft is None:
        raise Conflict
    if latest_draft.phase in {DraftPhase.SUBMITTED, DraftPhase.CLOSED}:
        raise Conflict
    if latest_draft.version != draft_version:
        raise Conflict
    if latest_draft.phase not in {DraftPhase.READY_TO_SUBMIT, DraftPhase.READY_TO_ESCALATE}:
        raise Conflict
    if intent == "submit" and latest_draft.phase != DraftPhase.READY_TO_SUBMIT:
        raise Conflict
    if intent == "escalate" and latest_draft.phase != DraftPhase.READY_TO_ESCALATE:
        raise Conflict

    if latest_draft.missing_fields:
        raise InvalidInput("Draft is incomplete and cannot be confirmed")

    fields = latest_draft.validated_fields
    if not isinstance(fields, dict):
        raise InvalidInput("Draft fields are invalid")

    category_raw = fields.get("category")
    try:
        category = Category(category_raw)
    except ValueError:
        raise InvalidInput("Draft category is missing or unsupported") from None

    expected_phase = (
        DraftPhase.READY_TO_ESCALATE
        if category == Category.SOFTWARE
        else DraftPhase.READY_TO_SUBMIT
    )
    if latest_draft.phase != expected_phase:
        raise Conflict

    created_at = datetime.now(UTC)
    try:
        priority_assessment = calculate_priority(
            fields.get("reported_impact"),
            fields.get("reported_urgency"),
            fields.get("priority_evidence"),
            created_at=created_at,
        )
    except ValueError as exc:
        raise InvalidInput(str(exc)) from None

    approver_id: UUID | None = None
    support_id: UUID | None = None
    revision_fields: dict[str, Any] = {}

    if category in {Category.EQUIPMENT, Category.ACCESS}:
        revision_fields, route = validate_request_details(db, requester, category, fields)
    if category == Category.EQUIPMENT:
        approver_id = _lock_eligible_approver(db, route, requester.id, "Direct Manager")
        ticket_status = "Pending approval"
    elif category == Category.ACCESS:
        existing_grant = db.scalar(
            select(AccessGrant.ticket_id).where(
                AccessGrant.requester_id == requester.id,
                AccessGrant.app_id == revision_fields["app_id"],
                AccessGrant.level == revision_fields["level"],
            )
        )
        if existing_grant is not None:
            closed_draft = IntakeDraft(
                conversation_id=conversation_id,
                version=draft_version + 1,
                phase=DraftPhase.CLOSED.value,
                validated_fields=dict(latest_draft.validated_fields),
                missing_fields=[],
                evidence_refs=list(latest_draft.evidence_refs),
                turn_id=latest_draft.turn_id,
            )
            db.add(closed_draft)
            snapshot = {
                "ticket_id": None,
                "approval_id": None,
                "conversation_id": str(conversation_id),
                "draft_version": draft_version,
                "revision": None,
                "ticket_version": None,
                "result_code": "already_held",
            }
            record_receipt(
                db,
                principal_key=principal_key,
                operation=CONFIRM_OPERATION,
                idempotency_key=idempotency_key,
                input_digest=input_digest,
                resource_id=conversation_id,
                http_status=200,
                response_snapshot=snapshot,
            )
            return ConfirmationResult(http_status=200, snapshot=snapshot, replayed=False)

        approver_id = _lock_eligible_approver(db, route, requester.id, "Application Owner")
        ticket_status = "Pending approval"
    else:
        product = _require_nonblank_str(
            fields.get("product"),
            detail="Software product is required",
            max_length=MAX_PRODUCT_LENGTH,
        )
        symptoms = _require_nonblank_str(
            fields.get("symptoms"), detail="Issue symptoms are required"
        )
        environment = _parse_optional_str(
            fields.get("environment"),
            detail="Environment must be valid text",
            max_length=MAX_ENVIRONMENT_LENGTH,
        )
        attempted_steps = _require_string_list(
            fields.get("attempted_steps", []), field_name="attempted_steps"
        )
        raw_sources = (
            fields["source_ids"] if "source_ids" in fields else list(latest_draft.evidence_refs)
        )
        source_ids = _require_string_list(raw_sources, field_name="source_ids")
        support_id = db.scalar(
            select(User.id)
            .join(UserRole, UserRole.user_id == User.id)
            .where(User.active, UserRole.role == Role.SUPPORT, User.id != requester.id)
            .order_by(User.id.asc())
            .limit(1)
            .with_for_update(read=True)
        )
        if support_id is None:
            raise InvalidInput("Escalation routing blocked: no eligible Support User available")
        ticket_status = "Open"
        revision_fields = {
            "product": product,
            "symptoms": symptoms,
            "environment": environment,
            "attempted_steps": attempted_steps,
            "source_ids": source_ids,
        }

    ticket = Ticket(
        requester_id=requester.id,
        conversation_id=conversation_id,
        draft_version=draft_version,
        category=category.value,
        status=ticket_status,
        current_rev=1,
        version=1,
        support_id=support_id,
        created_at=created_at,
        updated_at=created_at,
    )
    db.add(ticket)
    db.flush()

    revision = Revision(
        ticket_id=ticket.id,
        rev=1,
        category=category.value,
        author_id=requester.id,
        created_at=created_at,
        reported_impact=(
            priority_assessment.reported_impact.value
            if priority_assessment.reported_impact is not None
            else None
        ),
        reported_urgency=(
            priority_assessment.reported_urgency.value
            if priority_assessment.reported_urgency is not None
            else None
        ),
        priority_evidence=priority_assessment.priority_evidence,
        policy_version=priority_assessment.policy_version,
        priority=priority_assessment.priority.value,
        response_due_at=priority_assessment.response_due_at,
        disposition_due_at=priority_assessment.disposition_due_at,
        **revision_fields,
    )
    db.add(revision)
    db.flush()

    approval: Approval | None = None
    if approver_id is not None:
        approval = Approval(
            ticket_id=ticket.id,
            rev=1,
            approver_id=approver_id,
            decision="pending",
        )
        db.add(approval)
        db.flush()

    submitted_draft = IntakeDraft(
        conversation_id=conversation_id,
        version=draft_version + 1,
        phase=DraftPhase.SUBMITTED.value,
        validated_fields=dict(latest_draft.validated_fields),
        missing_fields=[],
        evidence_refs=list(latest_draft.evidence_refs),
        turn_id=latest_draft.turn_id,
    )
    db.add(submitted_draft)

    events = [
        TicketEvent(
            ticket_id=ticket.id,
            rev=1,
            actor_id=requester.id,
            action="created",
            from_status=None,
            to_status=ticket_status,
            public_note="Escalation submitted"
            if category == Category.SOFTWARE
            else "Request submitted",
            audit_details={
                "category": category.value,
                "draft_version": draft_version,
                "priority": priority_assessment.priority.value,
                "policy_version": priority_assessment.policy_version,
                "outcome": "created",
            },
            correlation_id=correlation_id,
            occurred_at=created_at,
        )
    ]
    if approval is not None:
        events.append(
            TicketEvent(
                ticket_id=ticket.id,
                rev=1,
                actor_id=None,
                action="approval_requested",
                from_status=None,
                to_status="Pending approval",
                public_note="Routed for approval",
                audit_details={
                    "approval_id": str(approval.id),
                    "approver_id": str(approval.approver_id),
                    "routing_basis": (
                        "direct_manager" if category == Category.EQUIPMENT else "application_owner"
                    ),
                    "outcome": "pending",
                },
                correlation_id=correlation_id,
                occurred_at=created_at + timedelta(microseconds=1),
            )
        )
    elif support_id is not None:
        events.append(
            TicketEvent(
                ticket_id=ticket.id,
                rev=1,
                actor_id=None,
                action="assigned",
                from_status=None,
                to_status="Open",
                public_note="Assigned to IT Support",
                audit_details={
                    "support_id": str(support_id),
                    "outcome": "assigned",
                },
                correlation_id=correlation_id,
                occurred_at=created_at + timedelta(microseconds=1),
            )
        )
    db.add_all(events)

    snapshot = {
        "ticket_id": str(ticket.id),
        "approval_id": str(approval.id) if approval is not None else None,
        "conversation_id": str(conversation_id),
        "draft_version": draft_version,
        "revision": 1,
        "ticket_version": 1,
        "result_code": "created",
    }
    record_receipt(
        db,
        principal_key=principal_key,
        operation=CONFIRM_OPERATION,
        idempotency_key=idempotency_key,
        input_digest=input_digest,
        resource_id=ticket.id,
        http_status=201,
        response_snapshot=snapshot,
    )
    return ConfirmationResult(http_status=201, snapshot=snapshot, replayed=False)


def confirm_and_create(
    engine: Engine,
    actor: Actor,
    *,
    conversation_id: UUID,
    draft_version: int,
    idempotency_key: str,
    confirmed: bool = True,
    intent: str | None = None,
    correlation_id: UUID | None = None,
) -> ConfirmationResult:
    """Confirm a versioned draft and atomically create the ticket and initial routing state."""
    if confirmed is not True:
        raise InvalidInput("Explicit confirmation is required")
    if type(draft_version) is not int or draft_version < 1:
        raise InvalidInput("Draft version must be a positive integer")
    try:
        validated_key = validate_idempotency_key(idempotency_key)
    except ValueError as exc:
        raise InvalidInput(str(exc)) from None
    if intent is not None and intent not in VALID_INTENTS:
        raise InvalidInput("Invalid confirmation intent")
    if Role.REQUESTER not in actor.roles:
        raise Inaccessible

    principal_key = user_principal(actor.user_id)
    input_digest = compute_input_digest(
        CONFIRM_OPERATION,
        {
            "conversation_id": str(conversation_id),
            "draft_version": draft_version,
            "confirmed": True,
            "intent": intent,
        },
    )
    corr_id = correlation_id or uuid4()

    try:
        with Session(engine) as db, db.begin():
            return _confirm_and_create_tx(
                db,
                actor,
                principal_key=principal_key,
                conversation_id=conversation_id,
                draft_version=draft_version,
                idempotency_key=validated_key,
                input_digest=input_digest,
                intent=intent,
                correlation_id=corr_id,
            )
    except IntegrityError as exc:
        if is_receipt_conflict(exc):
            with Session(engine) as db, db.begin():
                return _recover_competing_receipt(
                    db,
                    actor,
                    principal_key=principal_key,
                    conversation_id=conversation_id,
                    idempotency_key=validated_key,
                    input_digest=input_digest,
                )
        if is_unique_violation(exc, "tickets_conversation_id_key"):
            raise Conflict from None
        raise
