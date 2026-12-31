"""Exact, audience-scoped vector search and versioned citation lookup."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import inf
from time import monotonic
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError

from app.ai.adapter import ModelAdapter
from app.ai.limits import Blocked, Turn, bound_statement
from app.db.models import (
    Conversation,
    IntakeTurn,
    KnowledgeChunk,
    KnowledgeDocument,
    User,
)
from app.services.authorization import (
    Actor,
    Inaccessible,
    Role,
    active_role,
    owned_conversations,
)

TOP_K = 4


class Passage(BaseModel):
    chunk_id: UUID
    slug: str
    version: int
    title: str
    section: str
    ordinal: int
    text: str = Field(repr=False)


@dataclass(frozen=True)
class SearchResult:
    outcome: str
    passages: tuple[Passage, ...] = field(default=(), repr=False)


def _permitted(actor: Actor):
    return (
        select(
            KnowledgeChunk.id.label("chunk_id"),
            KnowledgeDocument.slug,
            KnowledgeDocument.version,
            KnowledgeDocument.title,
            KnowledgeChunk.section,
            KnowledgeChunk.ordinal,
            KnowledgeChunk.text,
        )
        .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeChunk.document_id)
        .where(
            KnowledgeDocument.audience == "employees",
            select(User.id).where(User.id == actor.user_id, User.active).exists(),
        )
    )


def get_passage(engine: Engine, actor: Actor, chunk_id: UUID) -> Passage:
    """Resolve an exact cited passage regardless of the document's activation status."""
    with engine.begin() as db:
        bound_statement(db, inf)
        row = (
            db.execute(_permitted(actor).where(KnowledgeChunk.id == chunk_id))
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise Inaccessible
    return Passage.model_validate(row)


def get_document_passage(engine: Engine, actor: Actor, slug: str, version: int) -> Passage:
    """Resolve the opening passage of an authorized historical document version."""
    with engine.begin() as db:
        bound_statement(db, inf)
        row = (
            db.execute(
                _permitted(actor)
                .where(KnowledgeDocument.slug == slug, KnowledgeDocument.version == version)
                .order_by(KnowledgeChunk.ordinal)
                .limit(1)
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise Inaccessible
    return Passage.model_validate(row)


def search(adapter: ModelAdapter, turn: Turn, query: str) -> SearchResult:
    """Search one authorized requester turn. Retrieval count/refinement belong to callers."""
    engine = adapter.engine
    settings = adapter.settings
    eligible = _permitted(turn.actor).where(KnowledgeDocument.active)
    if settings:
        eligible = eligible.where(KnowledgeDocument.embedding_model == settings.embedding_model)
    owned_turn = (
        owned_conversations(turn.actor)
        .with_only_columns(IntakeTurn.deadline_at, IntakeTurn.outcome)
        .select_from(Conversation)
        .join(IntakeTurn, IntakeTurn.conversation_id == Conversation.id)
        .where(
            Conversation.id == turn.conversation_id,
            IntakeTurn.turn_id == turn.turn_id,
            active_role(turn.actor, Role.REQUESTER),
        )
    )
    try:
        with engine.begin() as db:
            bound_statement(db, inf)
            row = db.execute(owned_turn).one_or_none()
            if row is None:
                raise Inaccessible
            if row.outcome is not None:
                return SearchResult("turn_closed")
            deadline = monotonic() + (row.deadline_at - datetime.now(UTC)).total_seconds()
            bound_statement(db, deadline)
            if not db.scalar(select(eligible.exists())):
                return SearchResult("success")
        embedded = adapter.embed_query(turn, query)
        if embedded.outcome != "success":
            return SearchResult(embedded.outcome)
        with engine.begin() as db:
            bound_statement(db, deadline)
            rows = db.execute(
                eligible.where(owned_turn.where(IntakeTurn.outcome.is_(None)).exists())
                .order_by(
                    KnowledgeChunk.embedding.cosine_distance(embedded.value),
                    KnowledgeDocument.slug,
                    KnowledgeDocument.version,
                    KnowledgeChunk.ordinal,
                )
                .limit(TOP_K)
            ).mappings()
            passages = tuple(Passage.model_validate(row) for row in rows)
            return (
                SearchResult("success", passages)
                if monotonic() < deadline
                else SearchResult("deadline")
            )
    except Blocked as stop:
        return SearchResult(str(stop))
    except SQLAlchemyError:
        return SearchResult("unavailable")
