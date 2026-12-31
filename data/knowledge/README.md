# Synthetic Knowledge-Base Corpus

This directory contains curated, versioned Markdown documents used by software troubleshooting. Seeding business records leaves the corpus untouched. The separate ingestion command chunks and embeds the documents.

## Document Format

Each file follows `<slug>.v<version>.md` with deterministic frontmatter fields:

- `slug`: Stable kebab-case document identifier.
- `version`: Positive integer version (`>= 1`). Historical versions remain preserved (`active: false`) so prior citations remain resolvable.
- `title`: Human-readable document title.
- `audience`: Restricted to `employees` for the MVP corpus (matching `kb_documents.audience`).
- `category`: `software` (troubleshooting guides) or `policy` (service-desk rules and procedures).
- `active`: `true` for the single active version per slug; `false` for superseded historical versions.
- `effective_date`: ISO-8601 effective date.
- `owner`: Internal owning team name.

## Inventory

- **14 active documents** across software troubleshooting (8 guides) and service-desk policies (6 guides).
- **1 superseded historical version** (`vpn-client-connection-troubleshooting.v1.md`, `active: false`) alongside its active replacement (`v2`) to support versioned citation tests in T12.
- Policy documents are cross-checked by `app.db.validate_seed` against the seeded equipment catalog, application access rules, and P1–P4 priority matrix to prevent contradictions.

## Ingest the corpus

Use the one-off initializer environment after applying the existing database
initialization. Set the established OpenAI model configuration, including
`OPENAI_API_KEY`, `EMBEDDING_INPUT_RATE`, and `DAILY_MODEL_BUDGET`. Unchanged
versions use zero provider calls. Use `--validate-only` to validate and chunk
the corpus without database or provider access.

From the repository root, with the initializer's database settings and model
settings exported in the shell:

```bash
uv run --locked --directory backend python -m app.retrieval.ingest --knowledge-dir ../data/knowledge
```

For local Compose, the API and initializer build from the repository root
using `backend/Dockerfile`. The image packages the corpus and tokenizer
vocabulary. Pass model settings from the shell to the one-off container:

```bash
docker compose --profile tools run --rm --build \
  -e OPENAI_API_KEY -e EMBEDDING_INPUT_RATE -e DAILY_MODEL_BUDGET \
  init python -m app.retrieval.ingest --knowledge-dir /app/data/knowledge
```

The ECS initialization task uses the same image. Inject the existing
initializer database settings and approved model secret and pricing settings.
Override its command with `python -m app.retrieval.ingest --knowledge-dir /app/data/knowledge`.
The initializer role publishes knowledge. Model spend goes through the runtime
role and the shared daily ledger. API startup performs no ingestion.

## Validate offline

Host validation requires the `o200k_base` vocabulary in the local tiktoken cache.
Populate the cache once while online, then run validation with the same cache:

```bash
uv run --locked --directory backend python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"
uv run --locked --offline --directory backend python -m app.retrieval.ingest --validate-only --knowledge-dir ../data/knowledge
```

The built backend image includes the corpus and vocabularies for chunking and
embedding limits. With the image available locally, validation can run with
networking disabled:

```bash
docker run --rm --pull never --network none --platform linux/amd64 desk-api:local \
  python -m app.retrieval.ingest --validate-only --knowledge-dir /app/data/knowledge
```

Replace `desk-api:local` with your local backend image tag.

## Versions and citations

The active version is the newest published version for a slug. Keep older
files available with `active: false`, and increment the version for changes
to Markdown or immutable metadata. Ingestion can retire a version explicitly.
Omitted files leave stored versions intact. The content hash covers the text
and immutable metadata. Activation may change without new embeddings. An
unchanged version keeps its document ID and zero-based chunk ordinals. An
embedding model change requires a deliberate corpus re-embedding operation.

Internal search returns up to four active employee-audience passages using
exact pgvector cosine distance. A stable reference is `(slug, version, ordinal)`,
and each passage also has a UUID. The authenticated `GET /api/kb/chunks/{chunk_id}`
endpoint returns the exact passage and source metadata, including historical
versions. The endpoint returns 404 for unknown or inaccessible chunks.
The authenticated `GET /api/kb/documents/{slug}/versions/{version}` route opens the
first passage of the requested version for seed references written as `slug#vN`.
