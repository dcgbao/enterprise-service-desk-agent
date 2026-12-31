"""Versioned Markdown format shared by seed validation and ingestion."""

import json
import re
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
from pathlib import Path

REQUIRED_KB_FIELDS = frozenset(
    {"slug", "version", "title", "audience", "category", "active", "effective_date", "owner"}
)
SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
FILENAME_PATTERN = re.compile(r"^([a-z0-9]+(?:-[a-z0-9]+)*)\.v([1-9][0-9]*)\.md$")
SECTION_HEADING_PATTERN = re.compile(r"^##\s+\S+", re.MULTILINE)


@dataclass(frozen=True)
class KnowledgeDocMetadata:
    path: Path
    slug: str
    version: int
    title: str
    audience: str
    category: str
    active: bool
    effective_date: str
    owner: str
    content_hash: str
    section_count: int
    body: str = field(repr=False)


def parse_document(path: Path) -> KnowledgeDocMetadata:
    raw = path.read_text(encoding="utf-8")
    if "\x00" in raw:
        raise ValueError(f"{path.name}: unexpected null character")
    if not raw.startswith("---\n"):
        raise ValueError(f"{path.name}: missing YAML-style frontmatter opening delimiter")
    end_marker = raw.find("\n---\n", 4)
    if end_marker == -1:
        raise ValueError(f"{path.name}: missing frontmatter closing delimiter")

    header_block = raw[4:end_marker]
    body = raw[end_marker + 5 :].strip()
    meta: dict[str, str] = {}
    for line in header_block.splitlines():
        if not line.strip():
            continue
        if ":" not in line:
            raise ValueError(f"{path.name}: malformed frontmatter line: {line!r}")
        key, value = line.split(":", 1)
        key = key.strip()
        if key not in REQUIRED_KB_FIELDS or key in meta:
            raise ValueError(f"{path.name}: unknown or duplicate frontmatter field")
        meta[key] = value.strip()

    missing = REQUIRED_KB_FIELDS - set(meta)
    if missing:
        raise ValueError(f"{path.name}: missing frontmatter fields: {sorted(missing)}")

    slug = meta["slug"]
    if not SLUG_PATTERN.match(slug):
        raise ValueError(f"{path.name}: invalid slug {slug!r}")

    try:
        version = int(meta["version"])
    except ValueError as err:
        raise ValueError(f"{path.name}: non-integer version {meta['version']!r}") from err
    if not 1 <= version <= 2_147_483_647:
        raise ValueError(f"{path.name}: version must be a positive PostgreSQL integer")

    match = FILENAME_PATTERN.match(path.name)
    if not match or match.group(1) != slug or int(match.group(2)) != version:
        raise ValueError(f"{path.name}: filename must match <slug>.v<version>.md")

    active_raw = meta["active"].lower()
    if active_raw not in {"true", "false"}:
        raise ValueError(f"{path.name}: active must be true or false")
    active = active_raw == "true"

    if meta["audience"] != "employees":
        raise ValueError(f"{path.name}: audience must be 'employees'")
    if meta["category"] not in {"software", "policy"}:
        raise ValueError(f"{path.name}: category must be 'software' or 'policy'")
    if not meta["title"] or not meta["owner"] or not meta["effective_date"]:
        raise ValueError(f"{path.name}: title, owner, and effective_date must be nonblank")

    date_pattern = r"\d{4}-\d{2}-\d{2}"
    try:
        if not re.fullmatch(date_pattern, meta["effective_date"]):
            raise ValueError
        date.fromisoformat(meta["effective_date"])
    except ValueError:
        raise ValueError(f"{path.name}: expected an ISO-8601 effective date") from None

    sections = SECTION_HEADING_PATTERN.findall(body)
    if len(sections) < 2:
        raise ValueError(f"{path.name}: expected at least two '##' sections for T12 chunking")

    return KnowledgeDocMetadata(
        path=path,
        slug=slug,
        version=version,
        title=meta["title"],
        audience=meta["audience"],
        category=meta["category"],
        active=active,
        effective_date=meta["effective_date"],
        owner=meta["owner"],
        content_hash=sha256(
            json.dumps(
                {"body": body, **{key: value for key, value in meta.items() if key != "active"}},
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest(),
        section_count=len(sections),
        body=body,
    )


def read_corpus(knowledge_dir: Path) -> list[KnowledgeDocMetadata]:
    """Load the curated Markdown format and validate version relationships."""
    if not knowledge_dir.is_dir():
        raise ValueError(f"Knowledge directory not found: {knowledge_dir}")

    doc_files = sorted(p for p in knowledge_dir.glob("*.md") if p.name.lower() != "readme.md")
    docs = [parse_document(path) for path in doc_files]

    seen_pairs: set[tuple[str, int]] = set()
    active_by_slug: dict[str, int] = {}
    for doc in docs:
        pair = (doc.slug, doc.version)
        if pair in seen_pairs:
            raise ValueError(f"Duplicate (slug, version): {pair}")
        seen_pairs.add(pair)
        if doc.active:
            if doc.slug in active_by_slug:
                raise ValueError(f"Multiple active versions for slug {doc.slug!r}")
            active_by_slug[doc.slug] = doc.version

    if not docs:
        raise ValueError("No versioned knowledge documents found")
    for doc in docs:
        if active_by_slug.get(doc.slug, doc.version) < doc.version:
            raise ValueError(f"Active version must be the latest for {doc.slug!r}")
    return docs
