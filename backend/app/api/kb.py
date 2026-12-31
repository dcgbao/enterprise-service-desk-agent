"""Authorized historical knowledge citation lookup."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request

from app.api.auth import current_actor
from app.retrieval.search import Passage, get_document_passage, get_passage
from app.services.authorization import Actor

router = APIRouter(prefix="/api/kb")


@router.get("/chunks/{chunk_id}")
def chunk(
    chunk_id: UUID, request: Request, actor: Annotated[Actor, Depends(current_actor)]
) -> Passage:
    return get_passage(request.app.state.database.engine, actor, chunk_id)


@router.get("/documents/{slug}/versions/{version}")
def document_version(
    slug: Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9-]{0,127}$")],
    version: Annotated[int, Path(ge=1)],
    request: Request,
    actor: Annotated[Actor, Depends(current_actor)],
) -> Passage:
    return get_document_passage(request.app.state.database.engine, actor, slug, version)
