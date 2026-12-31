"""Offline corpus and disposable PostgreSQL coverage for T12."""

import json
from dataclasses import replace
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from uuid import uuid4

import httpx2
import pytest
import tiktoken
from fastapi.testclient import TestClient
from model_fixture import config
from postgres_fixture import disposable_postgres
from sqlalchemy import event
from test_model_adapter import costs, counters, new_turn

from app.ai import limits
from app.ai.adapter import IngestionBatch, ModelAdapter
from app.ai.contracts import GroundedAnswer
from app.ai.provider import valid_vector
from app.db.connections import Database
from app.db.initialize import initialize, owner_engine
from app.db.seed import MANAGER, REQUESTER, seed
from app.main import create_app
from app.retrieval.chunks import chunk_document
from app.retrieval.corpus import parse_document, read_corpus
from app.retrieval.ingest import IngestionError, Publication, ingest
from app.retrieval.search import get_passage, search
from app.services.authorization import Actor, Inaccessible, Role

CORPUS = Path(__file__).resolve().parents[2] / "data" / "knowledge"
REQUESTER_ACTOR = Actor(REQUESTER, "Requester", frozenset({Role.REQUESTER}))
APPROVER_ACTOR = Actor(MANAGER, "Manager", frozenset({Role.APPROVER}))
ORIGIN = "http://127.0.0.1:3000"


@pytest.fixture
def tokenizer(monkeypatch):
    # The offline suite uses the real tokenizer implementation with a byte vocabulary.
    encoding = tiktoken.Encoding(
        "fixture",
        pat_str=r"(?s).+",
        mergeable_ranks={bytes([b]): b for b in range(256)},
        special_tokens={},
    )
    monkeypatch.setattr(tiktoken, "get_encoding", lambda _: encoding)
    return encoding


def document(
    path,
    *,
    slug="guide",
    version=1,
    active=True,
    body="## First\n\nCafé\n\n## Second\n\nInstructions",
):
    file = path / f"{slug}.v{version}.md"
    file.write_text(
        f"---\nslug: {slug}\nversion: {version}\ntitle: Guide\naudience: employees\n"
        f"category: software\nactive: {str(active).lower()}\neffective_date: 2026-01-20\n"
        f"owner: IT\n---\n{body}\n",
        encoding="utf-8",
    )
    return file


def test_section_chunks_unicode_tables_fences_and_exact_boundary(tmp_path, tokenizer):
    long = "áp dụng 😀. " * 150
    table = "| Column | Note |\n| --- | --- |\n| café | สวัสดี |"
    file = document(
        tmp_path,
        body=f"# Guide\n\n## Long\n\n{long}\n\n## Table\n{table}\n"
        "```markdown\n## code inside a fence\n```\n\n## Exact\n" + "x" * 391,
    )
    doc = parse_document(file)
    chunks = chunk_document(doc)
    assert chunks == chunk_document(doc)
    assert [part.ordinal for part in chunks] == list(range(len(chunks)))
    assert all(0 < len(tokenizer.encode_ordinary(part.text)) <= 400 for part in chunks)
    assert all("�" not in part.text for part in chunks)
    long_parts = [p.text for p in chunks if p.section.endswith("Long")]
    assert len(long_parts) > 2
    combined = "".join(long_parts)
    assert combined.count("áp dụng 😀.") >= 150
    assert all(
        any(left.rstrip().endswith(right[:n].rstrip()) for n in range(25, 65))
        for left, right in pairwise(long_parts)
    )
    assert any(table in p.text and "## code inside a fence" in p.text for p in chunks)
    assert all("code inside" not in p.section for p in chunks)
    assert chunks[-1].tokens == 400


@pytest.mark.parametrize(
    "replace_with",
    [
        ("owner: IT", "owner: IT\nowner: Other"),
        ("owner: IT", "owner: IT\nunknown: value"),
        ("2026-01-20", "2026-02-30"),
        ("employees", "public"),
        ("version: 1", "version: 2"),
    ],
)
def test_reject_bad_metadata(tmp_path, replace_with):
    file = document(tmp_path)
    file.write_text(file.read_text().replace(*replace_with), encoding="utf-8")
    with pytest.raises(ValueError):
        read_corpus(tmp_path)


def test_hash_does_not_depend_on_activation(tmp_path):
    first = parse_document(document(tmp_path))
    inactive = parse_document(document(tmp_path, active=False))
    changed = parse_document(document(tmp_path, body="## A\nNew\n## B\nText"))
    assert first.content_hash == inactive.content_hash != changed.content_hash
    document(tmp_path, version=2)
    document(tmp_path)
    with pytest.raises(ValueError, match="Multiple active"):
        read_corpus(tmp_path)


@pytest.mark.parametrize(
    "values",
    [[0.0] * 1536, [True] * 1536, [float("inf")] * 1536, [float("nan")] * 1536, [1.0] * 1535],
)
def test_invalid_cosine_vectors(values):
    assert not valid_vector(values, 1536)


@pytest.fixture(scope="module")
def kb_database():
    with disposable_postgres() as settings:
        initialize(settings)
        seed(settings)
        with Database(settings.runtime()) as runtime, owner_engine(settings) as writer:
            yield settings, runtime.engine, writer


@pytest.fixture
def kb(kb_database, tokenizer, monkeypatch):
    settings, engine, writer = kb_database
    with settings.connect() as db:
        db.execute("TRUNCATE kb_chunks, kb_documents, daily_model_usage")
    monkeypatch.setattr(limits, "_THROTTLE", limits.UserThrottle())
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    return settings, engine, writer


def model(engine, build=None, **settings):
    seen = []

    def send(request):
        assert str(request.url) == "https://api.openai.com/v1/embeddings"
        payload = json.loads(request.content)
        assert payload["dimensions"] == 1536 and payload["model"] == "text-embedding-3-small"
        texts = payload["input"]
        seen.append(texts)
        vectors = [[1.0, 0.0] + [0.0] * 1534 for _ in texts]
        if build:
            vectors = build(texts, vectors)
        body = {
            "model": payload["model"],
            "object": "list",
            "data": [
                {"object": "embedding", "index": i, "embedding": vector}
                for i, vector in enumerate(vectors)
            ],
            "usage": {"prompt_tokens": 7, "total_tokens": 7},
        }
        return httpx2.Response(
            200, content=json.dumps(body), headers={"Content-Type": "application/json"}
        )

    return ModelAdapter(engine, config(**settings), transport=httpx2.MockTransport(send)), seen


def test_fresh_corpus_repeat_and_historical_api(kb, monkeypatch):
    settings, engine, writer = kb

    query = "TLS handshake timeout"

    def verify_before_send(texts, vectors):
        assert costs(engine)[0] > 0
        if texts != [query]:
            with engine.connect() as db:
                assert db.exec_driver_sql("SELECT count(*) FROM kb_documents").scalar_one() == 0
            for text, vector in zip(texts, vectors, strict=True):
                if "handshake" not in text.lower():
                    vector[:2] = [0.0, 1.0]
        return vectors

    adapter, seen = model(engine, verify_before_send)
    publication = ingest(writer, adapter, CORPUS)
    assert publication.versions_added == 15 and publication.chunks_added >= 40
    calls = len(seen)
    assert calls > 0 and any(len(batch) > 1 for batch in seen)
    assert costs(engine) == (0, Decimal("0.0000007") * calls)
    assert ingest(writer, adapter, CORPUS) == Publication(0, 0, 0)
    assert len(seen) == calls
    with engine.connect() as db:
        assert (
            db.exec_driver_sql("SELECT count(*) FROM kb_documents WHERE active").scalar_one() == 14
        )
        chunk_id = db.exec_driver_sql(
            "SELECT c.id FROM kb_chunks c JOIN kb_documents d ON d.id=c.document_id "
            "WHERE d.slug='vpn-client-connection-troubleshooting' AND d.version=1 ORDER BY c.ordinal LIMIT 1"
        ).scalar_one()
    previous = get_passage(engine, APPROVER_ACTOR, chunk_id)
    assert previous.version == 1
    results = search(adapter, new_turn(settings, REQUESTER_ACTOR), query)
    assert results.outcome == "success"
    top = results.passages[0]
    assert top.slug == previous.slug and top.version == 2
    assert "handshake" in top.text.lower()

    monkeypatch.setenv("DATABASE_URL", str(settings.runtime().database_url))
    monkeypatch.setenv("BROWSER_ORIGIN", ORIGIN)
    with TestClient(create_app(), base_url=ORIGIN) as client:
        url = f"/api/kb/chunks/{chunk_id}"
        assert client.get(url).status_code == 401
        # The API dependency supplies the actor. The service still rechecks database activity.
        from app.api.auth import current_actor

        client.app.dependency_overrides[current_actor] = lambda: APPROVER_ACTOR
        assert client.get(url).json() == previous.model_dump(mode="json")
        assert client.get(f"/api/kb/chunks/{uuid4()}").status_code == 404
        with settings.connect() as db:
            db.execute("UPDATE users SET active=false WHERE id=%s", (MANAGER,))
        try:
            assert client.get(url).status_code == 404
        finally:
            with settings.connect() as db:
                db.execute("UPDATE users SET active=true WHERE id=%s", (MANAGER,))


def test_version_immutability_and_atomic_failed_upgrade(kb, tmp_path):
    _, engine, writer = kb
    first = document(tmp_path)
    adapter, seen = model(engine)
    ingest(writer, adapter, tmp_path)
    with engine.connect() as db:
        chunk_id = db.exec_driver_sql("SELECT id FROM kb_chunks WHERE ordinal=0").scalar_one()
    source = get_passage(engine, REQUESTER_ACTOR, chunk_id)
    original = first.read_text()
    first.write_text(original.replace("Café", "Rewritten"), encoding="utf-8")
    with pytest.raises(IngestionError, match="Same-version"):
        ingest(writer, adapter, tmp_path)
    assert len(seen) == 1

    document(tmp_path, active=False)
    document(tmp_path, version=2, body="## New\n" + "x" * 320 + "\n## More\n" + "y" * 320)
    failure_count = 0

    def fail_second(texts, vectors):
        nonlocal failure_count
        failure_count += 1
        return vectors if failure_count == 1 else []

    failing, requests = model(engine, fail_second, model_input_tokens=400, provider_retries=0)
    with pytest.raises(IngestionError, match="invalid_output"):
        ingest(writer, failing, tmp_path)
    assert len(requests) == 2
    with engine.connect() as db:
        assert db.exec_driver_sql("SELECT version, active FROM kb_documents").all() == [(1, True)]
        assert db.exec_driver_sql("SELECT count(*) FROM kb_chunks").scalar_one() == 2
    report = ingest(writer, adapter, tmp_path)
    assert report == Publication(1, 2, 1)
    assert get_passage(engine, REQUESTER_ACTOR, chunk_id) == source
    with engine.connect() as db:
        assert db.exec_driver_sql(
            "SELECT version, active FROM kb_documents ORDER BY version"
        ).all() == [(1, False), (2, True)]
    # A delayed older release cannot resurrect its version.
    (tmp_path / "guide.v2.md").unlink()
    first.write_text(original, encoding="utf-8")
    with pytest.raises(IngestionError, match="newer published"):
        ingest(writer, adapter, tmp_path)


def test_exact_cosine_ties_scope_top_k_and_normalized_citation(kb, tmp_path):
    settings, engine, writer = kb
    turn = new_turn(settings, REQUESTER_ACTOR)
    adapter, seen = model(engine)
    assert search(adapter, turn, "VPN handshake").passages == ()
    assert seen == []
    for rank in range(5):
        document(
            tmp_path,
            slug=f"guide-{rank}",
            body=f"## VPN\n\nRank {rank} — Cafe\u0301 VPN\n\n## End\nNotes",
        )
    document(tmp_path, slug="historical", active=False)

    def ranking(texts, vectors):
        for i, text in enumerate(texts):
            if "Rank" in text:
                rank = int(text.split("Rank ")[1][0])
                vectors[i][:2] = [4.0, 2.0] if rank in {1, 2} else [float(4 - rank), 4.0]
            elif text != "VPN handshake":
                vectors[i][:2] = [0.0, 4.0]
        return vectors

    ranked, seen = model(engine, ranking)
    ingest(writer, ranked, tmp_path)
    response = search(ranked, turn, "VPN handshake")
    assert response.outcome == "success"
    assert [p.slug for p in response.passages] == ["guide-1", "guide-2", "guide-0", "guide-3"]
    assert all(p.ordinal == 0 and p.version == 1 and p.section == "VPN" for p in response.passages)
    assert counters(engine, turn) == (1, 0)
    top = response.passages[0]
    passages = {str(top.chunk_id): top.text}
    answer = {
        "steps": [
            {
                "instruction": "Check VPN",
                "citations": [{"chunk_id": str(top.chunk_id), "span": "Café  VPN"}],
            }
        ]
    }
    GroundedAnswer.model_validate(answer).check_sources(passages)
    answer["steps"][0]["citations"][0]["chunk_id"] = str(uuid4())
    with pytest.raises(ValueError, match="Unsupported citation"):
        GroundedAnswer.model_validate(answer).check_sources(passages)
    with pytest.raises(Inaccessible):
        search(ranked, replace(turn, actor=APPROVER_ACTOR), "VPN handshake")
    with pytest.raises(Inaccessible):
        get_passage(engine, replace(REQUESTER_ACTOR, user_id=uuid4()), top.chunk_id)


@pytest.mark.parametrize("problem", ["count", "dimension", "nonfinite"])
def test_ingestion_retries_and_accounts_invalid_provider_replies(kb, problem):
    _, engine, _ = kb

    def invalid(texts, vectors):
        if problem == "count":
            return vectors[:1]
        vectors[0] = vectors[0][:-1] if problem == "dimension" else [float("inf")] * 1536
        return vectors

    adapter, seen = model(engine, invalid)
    result = adapter.embed_documents(IngestionBatch(), ("section A", "section B"))
    assert result.outcome == "invalid_output" and len(seen) == 2
    assert result.attempts[-1].turn_retries is None
    assert costs(engine) == (0, Decimal("0.0000014"))


def test_ingestion_budget_blocks_dispatch_without_turn(kb):
    _, engine, _ = kb
    adapter, seen = model(engine, daily_model_budget="0.0000001")
    assert adapter.embed_documents(IngestionBatch(), ("section",)).outcome == "spend_limit"
    assert not seen and costs(engine) is None


def test_publication_write_failure_rolls_back_activation(kb, tmp_path):
    _, engine, writer = kb
    document(tmp_path)
    adapter, _ = model(engine)
    ingest(writer, adapter, tmp_path)
    document(tmp_path, active=False)
    document(tmp_path, version=2)

    def fail_insert(conn, cursor, statement, params, context, executemany):
        if statement.startswith("INSERT INTO kb_chunks"):
            raise RuntimeError("injected write failure")

    event.listen(writer, "before_cursor_execute", fail_insert)
    try:
        with pytest.raises(RuntimeError, match="injected write failure"):
            ingest(writer, adapter, tmp_path)
    finally:
        event.remove(writer, "before_cursor_execute", fail_insert)
    with engine.connect() as db:
        assert db.exec_driver_sql("SELECT version, active FROM kb_documents").all() == [(1, True)]
        assert db.exec_driver_sql("SELECT count(*) FROM kb_chunks").scalar_one() == 2
    assert ingest(writer, adapter, tmp_path) == Publication(1, 2, 1)


def test_batch_limit_uses_embedding_tokenizer(kb, tmp_path, tokenizer, monkeypatch):
    _, engine, _ = kb

    class ChatTokenizer:
        @staticmethod
        def encode_ordinary(text):
            return text.split()

    def get_encoding(name):
        if name == "o200k_base":
            return ChatTokenizer()
        assert name == "cl100k_base"
        return tokenizer

    # Keep the real section splitter and control only its chunk sizes for this test.
    file = document(tmp_path)
    parts = chunk_document(parse_document(file))
    texts = tuple(part.text for part in parts)
    cap = max(len(tokenizer.encode_ordinary(text)) for text in texts)
    assert sum(len(ChatTokenizer.encode_ordinary(text)) for text in texts) <= cap
    assert sum(len(tokenizer.encode_ordinary(text)) for text in texts) > cap
    monkeypatch.setattr(tiktoken, "get_encoding", get_encoding)
    adapter, calls = model(engine, model_input_tokens=cap)
    result = adapter.embed_documents(IngestionBatch(), texts)
    assert result.outcome == "invalid_input" and not calls and costs(engine) is None

    # Simulate smaller chunk-token counts from the old tokenizer. The batch planner
    # must measure the original text independently of the chunker's token counts.
    from app.retrieval.ingest import _batches

    planned = list(
        _batches(
            (
                (("guide", 1), replace(part, tokens=len(ChatTokenizer.encode_ordinary(part.text))))
                for part in parts
            ),
            "text-embedding-3-small",
            cap,
        )
    )
    assert [[chunk.text for _, chunk in batch] for batch in planned] == [[text] for text in texts]


def test_partial_directory_cannot_leave_an_older_version_active(kb, tmp_path):
    _, engine, writer = kb
    first = document(tmp_path, version=2)
    adapter, calls = model(engine)
    ingest(writer, adapter, tmp_path)
    first.unlink()
    document(tmp_path, version=3, active=False)

    with pytest.raises(IngestionError, match="older than a newer published version"):
        ingest(writer, adapter, tmp_path)
    assert len(calls) == 1
    with engine.connect() as db:
        assert db.exec_driver_sql("SELECT version, active FROM kb_documents").all() == [(2, True)]

    # Both an older historical release and a newer active replacement are valid.
    document(tmp_path, version=3)
    document(tmp_path, version=1, active=False)
    assert ingest(writer, adapter, tmp_path).versions_added == 2
    with engine.connect() as db:
        assert db.exec_driver_sql(
            "SELECT version, active FROM kb_documents ORDER BY version"
        ).all() == [(1, False), (2, False), (3, True)]


def test_document_version_citation_route_preserves_history_and_authorization(kb, tmp_path, monkeypatch):
    settings, engine, writer = kb
    document(
        tmp_path,
        slug="desktop-sync-client-troubleshooting",
        version=1,
        active=False,
        body="## Cache\n\nV1 historical steps.\n\n## Notes\n\nArchived.",
    )
    document(
        tmp_path,
        slug="desktop-sync-client-troubleshooting",
        version=2,
        active=True,
        body="## Cache\n\nV2 current steps.\n\n## Notes\n\nCurrent.",
    )
    adapter, _ = model(engine)
    ingest(writer, adapter, tmp_path)

    monkeypatch.setenv("DATABASE_URL", str(settings.runtime().database_url))
    monkeypatch.setenv("BROWSER_ORIGIN", "http://127.0.0.1:3000")
    import secrets

    from fastapi.testclient import TestClient

    from app.db.demo_password import set_password
    from app.main import create_app

    password = secrets.token_urlsafe(24)
    set_password(settings, "demo.manager", password)
    with TestClient(create_app()) as client:
        # Unauthenticated request is rejected.
        assert (
            client.get("/api/kb/documents/desktop-sync-client-troubleshooting/versions/1").status_code
            == 401
        )
        login_res = client.post(
            "/api/auth/login",
            headers={"Origin": "http://127.0.0.1:3000"},
            json={"login": "demo.manager", "password": password},
        )
        assert login_res.status_code == 200

        # Historical v1 and active v2 both resolve accurately.
        v1 = client.get("/api/kb/documents/desktop-sync-client-troubleshooting/versions/1")
        assert v1.status_code == 200
        assert v1.json()["version"] == 1
        assert "V1 historical steps" in v1.json()["text"]

        v2 = client.get("/api/kb/documents/desktop-sync-client-troubleshooting/versions/2")
        assert v2.status_code == 200
        assert v2.json()["version"] == 2
        assert "V2 current steps" in v2.json()["text"]

        # Unknown version returns 404; invalid slug returns 422.
        assert (
            client.get("/api/kb/documents/desktop-sync-client-troubleshooting/versions/9").status_code
            == 404
        )
        assert client.get("/api/kb/documents/BAD_SLUG!/versions/1").status_code == 422

        # Deactivated user loses access at both auth (401) and service (Inaccessible) layers.
        with settings.connect() as db:
            db.execute("UPDATE users SET active=false WHERE id=%s", (MANAGER,))
        try:
            assert (
                client.get("/api/kb/documents/desktop-sync-client-troubleshooting/versions/1").status_code
                == 401
            )
            from app.retrieval.search import get_document_passage

            with pytest.raises(Inaccessible):
                get_document_passage(
                    engine,
                    Actor(MANAGER, "Operations", frozenset({Role.APPROVER})),
                    "desktop-sync-client-troubleshooting",
                    1,
                )
        finally:
            with settings.connect() as db:
                db.execute("UPDATE users SET active=true WHERE id=%s", (MANAGER,))
