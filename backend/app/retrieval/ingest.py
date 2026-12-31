"""Validate and ingest the curated corpus with the one-off initializer role."""

import argparse
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from app.ai.adapter import IngestionBatch, ModelAdapter
from app.ai.provider import valid_vector
from app.ai.tokens import embedding_token_count
from app.config import load_model_settings
from app.db.connections import Database
from app.db.initialize import InitSettings, owner_engine
from app.db.models import KnowledgeChunk, KnowledgeDocument
from app.retrieval.chunks import Chunk, chunk_document
from app.retrieval.corpus import KnowledgeDocMetadata, read_corpus


class IngestionError(Exception):
    """Sanitized ingestion failure."""


@dataclass(frozen=True)
class Publication:
    versions_added: int
    chunks_added: int
    activation_changes: int


def _existing(db: Session, docs: list[KnowledgeDocMetadata], model: str):
    rows = {
        (row.slug, row.version): row
        for row in db.scalars(
            select(KnowledgeDocument).where(KnowledgeDocument.slug.in_({doc.slug for doc in docs}))
        )
    }
    newest = {}
    active = {}
    for (slug, version), row in rows.items():
        newest[slug] = max(version, newest.get(slug, 0))
        if row.active:
            active[slug] = version
    for doc in docs:
        previous = rows.get((doc.slug, doc.version))
        if previous and previous.content_hash != doc.content_hash:
            raise IngestionError("Same-version content conflict. Publish a new version.")
        if previous and previous.embedding_model != model:
            raise IngestionError("Existing model differs. Re-embed before switching models.")
        newest[doc.slug] = max(doc.version, newest.get(doc.slug, 0))
        if doc.active:
            active[doc.slug] = doc.version
        elif active.get(doc.slug) == doc.version:
            del active[doc.slug]
    if any(version < newest[slug] for slug, version in active.items()):
        raise IngestionError("An active version would be older than a newer published version.")
    return rows


def _batches(
    chunks: Iterable[tuple[tuple[str, int], Chunk]], model: str, limit: int
) -> Iterator[list[tuple[tuple[str, int], Chunk]]]:
    batch, size = [], 0
    for key, chunk in chunks:
        tokens = embedding_token_count(model, chunk.text)
        if tokens > limit:
            raise IngestionError("A chunk exceeds the configured embedding input budget.")
        if size + tokens > limit:
            yield batch
            batch, size = [], 0
        batch.append((key, chunk))
        size += tokens
    if batch:
        yield batch


def ingest(engine: Engine, adapter: ModelAdapter, knowledge_dir: Path) -> Publication:
    """Prepare changed versions off-transaction, then publish the corpus in one commit."""
    docs = read_corpus(knowledge_dir)
    # Validate and chunk all input before reserving provider spend.
    chunks = {(doc.slug, doc.version): chunk_document(doc) for doc in docs}
    settings = adapter.settings
    if settings is None:
        raise IngestionError("Embedding configuration unavailable.")
    model = settings.embedding_model
    with Session(engine) as db:
        existing = _existing(db, docs, model)
    pending = (
        (key, chunk) for key, parts in chunks.items() if key not in existing for chunk in parts
    )
    vectors = {}
    for batch in _batches(pending, model, settings.model_input_tokens):
        result = adapter.embed_documents(IngestionBatch(), tuple(chunk.text for _, chunk in batch))
        if result.outcome != "success":
            raise IngestionError(f"Embedding batch failed ({result.outcome}).")
        if len(result.value) != len(batch) or not all(
            valid_vector(vector, settings.embedding_dimensions) for vector in result.value
        ):
            raise IngestionError("Unexpected embedding result.")
        for (key, chunk), vector in zip(batch, result.value, strict=True):
            vectors[key, chunk.ordinal] = vector

    added = count = changes = 0
    with Session(engine) as db, db.begin():
        # Serialize publication only. No locks or connections span provider calls.
        connection = db.connection()
        connection.exec_driver_sql("SET LOCAL lock_timeout = 3000")
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(hashtext('desk.kb.publish'))")
        existing = _existing(db, docs, model)
        for doc in docs:
            if doc.active:
                changes += db.execute(
                    update(KnowledgeDocument)
                    .where(
                        KnowledgeDocument.slug == doc.slug,
                        KnowledgeDocument.version != doc.version,
                        KnowledgeDocument.active,
                    )
                    .values(active=False)
                    .execution_options(synchronize_session="fetch")
                ).rowcount
        for doc in docs:
            key = (doc.slug, doc.version)
            if row := existing.get(key):
                if row.active != doc.active:
                    row.active = doc.active
                    changes += 1
                continue
            doc_id = uuid5(NAMESPACE_URL, f"urn:desk:kb:{doc.slug}:v{doc.version}")
            db.add(
                KnowledgeDocument(
                    id=doc_id,
                    slug=doc.slug,
                    version=doc.version,
                    title=doc.title,
                    audience=doc.audience,
                    active=doc.active,
                    content_hash=doc.content_hash,
                    embedding_model=model,
                )
            )
            db.flush()
            db.add_all(
                KnowledgeChunk(
                    id=uuid5(doc_id, str(chunk.ordinal)),
                    document_id=doc_id,
                    ordinal=chunk.ordinal,
                    section=chunk.section,
                    text=chunk.text,
                    embedding=vectors[key, chunk.ordinal],
                )
                for chunk in chunks[key]
            )
            added += 1
            count += len(chunks[key])
    return Publication(added, count, changes)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--knowledge-dir", type=Path, required=True)
    parser.add_argument("--validate-only", action="store_true", help="Validate and chunk offline")
    args = parser.parse_args()
    try:
        if args.validate_only:
            docs = read_corpus(args.knowledge_dir)
            chunks = sum(len(chunk_document(doc)) for doc in docs)
            print(f"Validated {len(docs)} document versions and {chunks} chunks.")
            return
        settings = InitSettings()
        runtime = Database(settings.runtime())
        try:
            with owner_engine(settings) as writer:
                result = ingest(
                    writer, ModelAdapter(runtime.engine, load_model_settings()), args.knowledge_dir
                )
        finally:
            runtime.close()
    except IngestionError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:  # noqa: BLE001 - keep database, source and credential details private
        raise SystemExit(
            f"Knowledge ingestion failed ({type(exc).__name__}). Check configuration and corpus."
        ) from None
    print(
        f"Published {result.versions_added} versions and {result.chunks_added} chunks. "
        f"Updated {result.activation_changes} existing activation flags."
    )


if __name__ == "__main__":
    main()
