"""Deterministic section-aware windows over the original Markdown."""

import re
from bisect import bisect_left
from collections.abc import Iterator
from dataclasses import dataclass, field

import tiktoken

from app.retrieval.corpus import KnowledgeDocMetadata

CHUNK_TOKENS = 400
OVERLAP_TOKENS = 60
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


@dataclass(frozen=True)
class Chunk:
    ordinal: int
    section: str
    text: str = field(repr=False)
    tokens: int


def sections(doc: KnowledgeDocMetadata) -> Iterator[tuple[str, str]]:
    headings: list[tuple[int, str]] = []
    lines: list[str] = []
    label = doc.title
    heading = ""
    fence = ""
    for line in doc.body.splitlines(keepends=True):
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        elif match := _HEADING.match(line):
            passage = "".join(lines)
            if passage.strip():
                yield label, (heading + passage).strip("\n")
            level = len(match[1])
            while headings and headings[-1][0] >= level:
                headings.pop()
            title = re.sub(r"\s+#+$", "", match[2]).strip()
            headings.append((level, title))
            label = " › ".join(title for _, title in headings)
            heading = line
            lines.clear()
            continue
        lines.append(line)
    passage = "".join(lines)
    if passage.strip():
        yield label, (heading + passage).strip("\n")


def chunk_document(doc: KnowledgeDocMetadata) -> list[Chunk]:
    encoding = tiktoken.get_encoding("o200k_base")
    chunks = []
    for section, text in sections(doc):
        tokens = encoding.encode_ordinary(text)
        _, offsets = encoding.decode_with_offsets(tokens)
        offsets.append(len(text))
        start = 0
        while start < len(tokens):
            end = min(start + CHUNK_TOKENS, len(tokens))
            # BPE can split a Unicode code point. Slice the source at whole characters.
            while offsets[end] == offsets[end - 1]:
                end -= 1
            if end < len(tokens):
                # Preserve whole Markdown lines when a boundary is close to the token target.
                line_end = text.rfind("\n", offsets[end - 40], offsets[end])
                if line_end >= 0:
                    end = bisect_left(offsets, line_end + 1, end - 40, end + 1)
            passage = text[offsets[start] : offsets[end]].strip("\n")
            size = len(encoding.encode_ordinary(passage))
            while size > CHUNK_TOKENS:
                end -= 1
                while offsets[end] == offsets[end - 1]:
                    end -= 1
                passage = text[offsets[start] : offsets[end]].strip("\n")
                size = len(encoding.encode_ordinary(passage))
            if passage.strip():
                chunks.append(Chunk(len(chunks), section, passage, size))
            if end == len(tokens):
                break
            next_start = max(start + 1, end - OVERLAP_TOKENS)
            while offsets[next_start] == offsets[next_start - 1]:
                next_start += 1
            start = next_start
    if not chunks:
        raise ValueError(f"{doc.path.name}: no Markdown passages to ingest")
    return chunks
