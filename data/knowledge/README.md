# Synthetic Knowledge-Base Corpus

This directory contains curated, versioned Markdown documents prepared for T12 ingestion and retrieval. No chunking, embedding generation, or vector storage occurs in T11.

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
