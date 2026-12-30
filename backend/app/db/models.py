"""Application-owned PostgreSQL records. The saver manages its own schema."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, ClassVar
from uuid import UUID

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    type_annotation_map: ClassVar = {
        str: Text,
        datetime: DateTime(timezone=True),
        dict: JSONB,
        list: JSONB,
    }


Id = Annotated[UUID, mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))]
CreatedAt = Annotated[datetime, mapped_column(server_default=text("now()"))]
Counter = Annotated[int, mapped_column(server_default="0")]
Amount = Annotated[Decimal, mapped_column(Numeric(20, 10), server_default="0")]

CATEGORIES = "('software', 'equipment', 'access')"
STATUSES = (
    "('Open', 'Pending approval', 'Approved', 'In progress', 'Needs attention', "
    "'Resolved', 'Rejected', 'Fulfilled', 'Failed')"
)
LEVELS = "('read_only', 'edit')"


class User(Base):
    __tablename__ = "users"
    id: Mapped[Id]
    login: Mapped[str] = mapped_column(unique=True)
    display_name: Mapped[str]
    password_hash: Mapped[str]
    active: Mapped[bool]
    department: Mapped[str]
    manager_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    __table_args__ = (
        CheckConstraint("login = lower(btrim(login)) AND login <> ''"),
        CheckConstraint("manager_id <> id"),
    )


class UserRole(Base):
    __tablename__ = "user_roles"
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    role: Mapped[str] = mapped_column(primary_key=True)
    __table_args__ = (CheckConstraint("role IN ('requester', 'support', 'approver')"),)


class Session(Base):
    __tablename__ = "sessions"
    token_digest: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    csrf_secret: Mapped[str]
    expires_at: Mapped[datetime] = mapped_column(index=True)


class Application(Base):
    __tablename__ = "applications"
    id: Mapped[Id]
    name: Mapped[str] = mapped_column(unique=True)
    active: Mapped[bool]
    owner_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))


class AccessRule(Base):
    __tablename__ = "access_rules"
    app_id: Mapped[UUID] = mapped_column(ForeignKey("applications.id"), primary_key=True)
    level: Mapped[str] = mapped_column(primary_key=True)
    department: Mapped[str] = mapped_column(primary_key=True)
    __table_args__ = (CheckConstraint(f"level IN {LEVELS}"),)


class Conversation(Base):
    __tablename__ = "conversations"
    id: Mapped[Id]
    requester_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[CreatedAt]
    next_sequence: Mapped[int] = mapped_column(server_default="1")
    __table_args__ = (
        UniqueConstraint("id", "requester_id"),
        CheckConstraint("next_sequence >= 1"),
        Index("ix_conversations_requester_created", "requester_id", "created_at"),
    )


class IntakeTurn(Base):
    __tablename__ = "intake_turns"
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id"), primary_key=True)
    turn_id: Mapped[UUID] = mapped_column(primary_key=True)
    deadline_at: Mapped[datetime]
    provider_attempts: Mapped[Counter]
    retries_used: Mapped[Counter]
    graph_steps: Mapped[Counter]
    outcome: Mapped[str | None]
    __table_args__ = (
        CheckConstraint("provider_attempts >= 0 AND retries_used >= 0 AND graph_steps >= 0"),
    )


class IntakeDraft(Base):
    __tablename__ = "intake_drafts"
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id"), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    phase: Mapped[str]
    validated_fields: Mapped[dict]
    missing_fields: Mapped[list]
    evidence_refs: Mapped[list]
    turn_id: Mapped[UUID]
    created_at: Mapped[CreatedAt]
    __table_args__ = (
        ForeignKeyConstraint(
            ["conversation_id", "turn_id"], ["intake_turns.conversation_id", "intake_turns.turn_id"]
        ),
        CheckConstraint("version >= 1"),
        CheckConstraint(
            "phase IN ('collecting', 'ready_to_submit', 'ready_to_escalate', 'submitted', 'closed')"
        ),
        CheckConstraint("jsonb_typeof(validated_fields) = 'object'"),
        CheckConstraint("jsonb_typeof(missing_fields) = 'array'"),
        CheckConstraint("jsonb_typeof(evidence_refs) = 'array'"),
    )


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[Id]
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id"))
    turn_id: Mapped[UUID]
    position: Mapped[int]
    sequence: Mapped[int]
    speaker: Mapped[str]
    display_text: Mapped[str]
    citations: Mapped[list]
    created_at: Mapped[CreatedAt]
    __table_args__ = (
        ForeignKeyConstraint(
            ["conversation_id", "turn_id"], ["intake_turns.conversation_id", "intake_turns.turn_id"]
        ),
        UniqueConstraint("conversation_id", "turn_id", "position"),
        UniqueConstraint("conversation_id", "sequence"),
        CheckConstraint("position >= 0 AND sequence >= 1"),
        CheckConstraint("speaker IN ('requester', 'agent', 'system')"),
        CheckConstraint("jsonb_typeof(citations) = 'array'"),
    )


class Ticket(Base):
    __tablename__ = "tickets"
    id: Mapped[Id]
    requester_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    conversation_id: Mapped[UUID | None] = mapped_column(unique=True)
    draft_version: Mapped[int | None]
    category: Mapped[str]
    status: Mapped[str]
    current_rev: Mapped[int]
    version: Mapped[int]
    support_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    fulfillment_started_at: Mapped[datetime | None]
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[CreatedAt]
    __table_args__ = (
        UniqueConstraint("id", "category"),
        UniqueConstraint("id", "requester_id"),
        ForeignKeyConstraint(
            ["conversation_id", "requester_id"], ["conversations.id", "conversations.requester_id"]
        ),
        ForeignKeyConstraint(
            ["conversation_id", "draft_version"],
            ["intake_drafts.conversation_id", "intake_drafts.version"],
            match="FULL",
        ),
        ForeignKeyConstraint(
            ["id", "current_rev"],
            ["revisions.ticket_id", "revisions.rev"],
            name="fk_ticket_current_revision",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint("support_id <> requester_id"),
        CheckConstraint("version >= 1"),
        CheckConstraint(f"category IN {CATEGORIES}"),
        CheckConstraint(f"status IN {STATUSES}"),
        Index("ix_tickets_requester_updated", "requester_id", "updated_at"),
        Index("ix_tickets_support_status", "support_id", "status"),
    )


class Revision(Base):
    __tablename__ = "revisions"
    ticket_id: Mapped[UUID] = mapped_column(primary_key=True)
    rev: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[str]
    author_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[CreatedAt]
    reported_impact: Mapped[str | None]
    reported_urgency: Mapped[str | None]
    priority_evidence: Mapped[str | None]
    policy_version: Mapped[str]
    priority: Mapped[str]
    response_due_at: Mapped[datetime]
    disposition_due_at: Mapped[datetime]
    product: Mapped[str | None]
    symptoms: Mapped[str | None]
    environment: Mapped[str | None]
    attempted_steps: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    source_ids: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    item_id: Mapped[UUID | None] = mapped_column(ForeignKey("equipment_items.id"))
    quantity: Mapped[int | None]
    justification: Mapped[str | None]
    app_id: Mapped[UUID | None] = mapped_column(ForeignKey("applications.id"))
    level: Mapped[str | None]
    __table_args__ = (
        ForeignKeyConstraint(["ticket_id", "category"], ["tickets.id", "tickets.category"]),
        UniqueConstraint("ticket_id", "rev", "item_id"),
        UniqueConstraint("ticket_id", "rev", "app_id", "level"),
        CheckConstraint("rev >= 1"),
        CheckConstraint("reported_impact IN ('individual', 'team', 'organization')"),
        CheckConstraint("reported_urgency IN ('blocked', 'degraded', 'routine')"),
        CheckConstraint("priority IN ('P1', 'P2', 'P3', 'P4')"),
        CheckConstraint(f"level IN {LEVELS}"),
        CheckConstraint("quantity BETWEEN 1 AND 5"),
        CheckConstraint(
            """
            CASE WHEN category = 'software' THEN
                product IS NOT NULL AND symptoms IS NOT NULL
                AND attempted_steps IS NOT NULL AND jsonb_typeof(attempted_steps) = 'array'
                AND source_ids IS NOT NULL AND jsonb_typeof(source_ids) = 'array'
                AND justification IS NULL
            ELSE
                num_nonnulls(product, symptoms, environment, attempted_steps, source_ids) = 0
                AND justification IS NOT NULL AND justification ~ '[^[:space:]]'
            END
        """,
            name="revision_details",
        ),
        CheckConstraint("(category = 'equipment') = (item_id IS NOT NULL)"),
        CheckConstraint("(category = 'equipment') = (quantity IS NOT NULL)"),
        CheckConstraint("(category = 'access') = (app_id IS NOT NULL)"),
        CheckConstraint("(category = 'access') = (level IS NOT NULL)"),
    )


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[Id]
    ticket_id: Mapped[UUID]
    rev: Mapped[int]
    approver_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    decision: Mapped[str]
    reason: Mapped[str | None]
    decided_at: Mapped[datetime | None]
    invalidated_at: Mapped[datetime | None]
    workflow_consumed_at: Mapped[datetime | None]
    __table_args__ = (
        ForeignKeyConstraint(["ticket_id", "rev"], ["revisions.ticket_id", "revisions.rev"]),
        CheckConstraint("decision IN ('pending', 'approved', 'rejected')"),
        CheckConstraint("(decision = 'pending') = (decided_at IS NULL)"),
        CheckConstraint(
            "decision <> 'rejected' OR (reason IS NOT NULL AND reason ~ '[^[:space:]]')"
        ),
        Index(
            "uq_approvals_current",
            "ticket_id",
            unique=True,
            postgresql_where=text("invalidated_at IS NULL"),
        ),
        Index(
            "ix_approvals_current",
            "approver_id",
            "decision",
            postgresql_where=text("invalidated_at IS NULL"),
        ),
    )


class TicketEvent(Base):
    """Internal history. Project permitted timeline fields explicitly for user-facing DTOs."""

    __tablename__ = "ticket_events"
    id: Mapped[Id]
    ticket_id: Mapped[UUID]
    rev: Mapped[int]
    actor_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str]
    from_status: Mapped[str | None]
    to_status: Mapped[str | None]
    public_note: Mapped[str | None]
    audit_details: Mapped[dict]
    correlation_id: Mapped[UUID]
    occurred_at: Mapped[CreatedAt]
    __table_args__ = (
        ForeignKeyConstraint(["ticket_id", "rev"], ["revisions.ticket_id", "revisions.rev"]),
        CheckConstraint(f"from_status IN {STATUSES}"),
        CheckConstraint(f"to_status IN {STATUSES}"),
        CheckConstraint("jsonb_typeof(audit_details) = 'object'", name="ck_event_audit_object"),
        CheckConstraint(
            "action IN ('created', 'revised', 'assigned', 'approval_requested', 'approved', "
            "'rejected', 'invalidated', 'rerouted', 'started', 'work_recorded', 'resolved', "
            "'fulfillment_attempted', 'fulfilled', 'needs_attention', 'reconciled', 'retried', 'failed')"
        ),
        Index("ix_ticket_events_order", "ticket_id", "occurred_at", "id"),
    )


class CommandReceipt(Base):
    __tablename__ = "command_receipts"
    principal_key: Mapped[str] = mapped_column(primary_key=True)
    operation: Mapped[str] = mapped_column(primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(primary_key=True)
    input_digest: Mapped[str]
    resource_id: Mapped[UUID]
    http_status: Mapped[int]
    response_snapshot: Mapped[dict]
    created_at: Mapped[CreatedAt]
    __table_args__ = (
        CheckConstraint("http_status BETWEEN 100 AND 599"),
        CheckConstraint("jsonb_typeof(response_snapshot) = 'object'"),
        CheckConstraint(
            "response_snapshot - ARRAY['resource_id', 'conversation_id', 'turn_id', 'message_id', "
            "'ticket_id', 'approval_id', 'revision', 'rev', 'version', 'draft_version', "
            "'ticket_version', 'result_code'] = '{}'::jsonb"
        ),
        CheckConstraint(
            """NOT jsonb_path_exists(response_snapshot, '$.* ? (@.type() == "object" || @.type() == "array")')"""
        ),
    )


class EquipmentItem(Base):
    __tablename__ = "equipment_items"
    id: Mapped[Id]
    normalized_name: Mapped[str] = mapped_column(unique=True)
    active: Mapped[bool]


class Asset(Base):
    __tablename__ = "assets"
    id: Mapped[Id]
    asset_tag: Mapped[str] = mapped_column(unique=True)
    item_id: Mapped[UUID] = mapped_column(ForeignKey("equipment_items.id"))
    __table_args__ = (
        UniqueConstraint("id", "item_id"),
        Index("ix_assets_item_id", "item_id", "id"),
    )


class EquipmentAllocation(Base):
    __tablename__ = "equipment_allocations"
    asset_id: Mapped[UUID] = mapped_column(primary_key=True)
    item_id: Mapped[UUID]
    requester_id: Mapped[UUID] = mapped_column(index=True)
    ticket_id: Mapped[UUID]
    rev: Mapped[int]
    allocated_at: Mapped[CreatedAt]
    __table_args__ = (
        ForeignKeyConstraint(["asset_id", "item_id"], ["assets.id", "assets.item_id"]),
        ForeignKeyConstraint(
            ["ticket_id", "rev", "item_id"],
            ["revisions.ticket_id", "revisions.rev", "revisions.item_id"],
        ),
        ForeignKeyConstraint(["ticket_id", "requester_id"], ["tickets.id", "tickets.requester_id"]),
        Index("ix_allocations_revision", "ticket_id", "rev"),
    )


class AccessGrant(Base):
    __tablename__ = "access_grants"
    ticket_id: Mapped[UUID] = mapped_column(primary_key=True)
    rev: Mapped[int]
    requester_id: Mapped[UUID]
    app_id: Mapped[UUID]
    level: Mapped[str]
    granted_at: Mapped[CreatedAt]
    __table_args__ = (
        ForeignKeyConstraint(["ticket_id", "requester_id"], ["tickets.id", "tickets.requester_id"]),
        ForeignKeyConstraint(
            ["ticket_id", "rev", "app_id", "level"],
            ["revisions.ticket_id", "revisions.rev", "revisions.app_id", "revisions.level"],
        ),
        UniqueConstraint("requester_id", "app_id", "level"),
    )


class KnowledgeDocument(Base):
    __tablename__ = "kb_documents"
    id: Mapped[Id]
    slug: Mapped[str]
    version: Mapped[int]
    title: Mapped[str]
    audience: Mapped[str]
    active: Mapped[bool]
    content_hash: Mapped[str]
    embedding_model: Mapped[str]
    __table_args__ = (
        UniqueConstraint("slug", "version"),
        CheckConstraint("version >= 1 AND audience = 'employees'"),
        Index("uq_kb_active_slug", "slug", unique=True, postgresql_where=text("active")),
    )


class KnowledgeChunk(Base):
    __tablename__ = "kb_chunks"
    id: Mapped[Id]
    document_id: Mapped[UUID] = mapped_column(ForeignKey("kb_documents.id"))
    ordinal: Mapped[int]
    section: Mapped[str]
    text: Mapped[str]
    embedding: Mapped[list[float]] = mapped_column(Vector(1536))
    __table_args__ = (UniqueConstraint("document_id", "ordinal"),)


class DailyModelUsage(Base):
    __tablename__ = "daily_model_usage"
    usage_date: Mapped[date] = mapped_column(primary_key=True)
    reserved: Mapped[Amount]
    spent: Mapped[Amount]
    __table_args__ = (CheckConstraint("reserved >= 0 AND spent >= 0"),)
