"""Run with pytest and a local Docker daemon. No external database is used."""

import os
import secrets
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from langgraph.checkpoint.base import empty_checkpoint
from psycopg import errors
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from app.db.connections import Database, migration_config
from app.db.initialize import InitSettings, initialize, owner_engine
from app.db.models import Base, TicketEvent
from app.db.seed import ASSET, HEADSET, MANAGER, REQUESTER, SUPPORT, seed
from app.main import create_app


@contextmanager
def disposable_postgres():
    dockerfile = Path(__file__).resolve().parents[2] / "docker/postgres.Dockerfile"
    image = dockerfile.read_text().split()[1]
    owner_password = secrets.token_hex(24)
    runtime_password = secrets.token_hex(24)
    container = subprocess.check_output(
        [
            "docker",
            "run",
            "--detach",
            "--rm",
            "--platform",
            "linux/amd64",
            "--publish",
            "127.0.0.1::5432",
            "--tmpfs",
            "/var/lib/postgresql/data",
            "--env",
            "POSTGRES_USER=desk",
            "--env",
            "POSTGRES_PASSWORD",
            image,
        ],
        env={**os.environ, "POSTGRES_PASSWORD": owner_password},
        text=True,
    ).strip()
    try:
        address = subprocess.check_output(
            ["docker", "port", container, "5432/tcp"], text=True
        ).strip()
        settings = InitSettings(
            pghost="127.0.0.1",
            pgport=int(address.split(":")[-1]),
            pgdatabase="desk",
            pguser="desk",
            pgpassword=owner_password,
            pgsslmode="disable",
            runtime_database_url=f"postgresql://desk_runtime:{runtime_password}@{address}/desk",
        )
        for _ in range(60):
            try:
                with settings.connect():
                    break
            except psycopg.OperationalError:
                time.sleep(0.5)
        else:
            pytest.fail("Disposable PostgreSQL did not start")
        yield settings
    finally:
        subprocess.run(["docker", "rm", "-f", container], check=True, stdout=subprocess.DEVNULL)


@pytest.fixture(scope="module")
def postgres():
    with disposable_postgres() as settings:
        initialize(settings)
        seed(settings)
        yield settings


@pytest.fixture
def owner(postgres):
    with postgres.connect() as connection, connection.transaction(force_rollback=True):
        yield connection


def test_initialization_and_seed_repeat(postgres):
    def snapshot():
        with postgres.connect() as db:
            return (
                db.execute(
                    "SELECT id, manager_id, password_hash FROM users ORDER BY id"
                ).fetchall(),
                db.execute("SELECT user_id, role FROM user_roles ORDER BY role").fetchall(),
                db.execute("SELECT id, item_id FROM assets").fetchall(),
            )

    first = snapshot()
    # Initialization should repair accidental grants on a subsequent run.
    with postgres.connect() as db:
        db.execute("GRANT UPDATE ON users TO desk_runtime")
    initialize(postgres)
    seed(postgres)
    assert first == snapshot()
    assert len(first[0]) == 3
    assert first[1] == [(MANAGER, "approver"), (REQUESTER, "requester"), (SUPPORT, "support")]
    assert first[2] == [(ASSET, HEADSET)]
    with postgres.connect() as db:
        assert db.execute(
            "SELECT has_table_privilege('desk_runtime', 'users', 'UPDATE')"
        ).fetchone() == (False,)
        assert db.execute("SHOW server_version_num").fetchone()[0].startswith("17")
        assert db.execute(
            "SELECT extversion FROM pg_extension WHERE extname = 'vector'"
        ).fetchone() == ("0.8.2",)
        assert db.execute(
            "SELECT manager_id FROM users WHERE id = %s", (REQUESTER,)
        ).fetchone() == (MANAGER,)
        assert db.execute("SELECT bool_and(active) FROM users").fetchone() == (True,)
        assert db.execute("SELECT count(*) FROM equipment_allocations").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM equipment_items WHERE active").fetchone() == (1,)
    with owner_engine(postgres) as engine:
        assert set(inspect(engine).get_table_names(schema="public")) == set(
            Base.metadata.tables
        ) | {"alembic_version"}
        assert set(inspect(engine).get_table_names(schema="checkpoints")) == {
            "checkpoint_migrations",
            "checkpoints",
            "checkpoint_blobs",
            "checkpoint_writes",
        }


def test_migration_matches_orm(postgres):
    with owner_engine(postgres) as engine, engine.connect() as db:
        assert compare_metadata(MigrationContext.configure(db), Base.metadata) == []
        assert db.exec_driver_sql("""
            SELECT convalidated FROM pg_constraint
            WHERE conrelid = 'ticket_events'::regclass AND conname = 'ck_event_audit_object'
        """).scalar_one()


@pytest.mark.parametrize("legacy_array", [False, True])
def test_upgrade_populated_storage(legacy_array):
    # Exercise rollback and upgrade in an independent cluster, including the
    # previous role grants and an already initialized checkpoint schema.
    with disposable_postgres() as settings:
        initialize(settings)
        seed(settings)
        with owner_engine(settings) as engine, engine.begin() as db:
            config = migration_config()
            config.attributes["connection"] = db
            command.downgrade(config, "0001_storage")
        with settings.connect() as db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
                "0001_storage",
            )
            ticket = equipment_ticket(db)
            event_id = db.execute(
                """INSERT INTO ticket_events (ticket_id, rev, action, audit_details, correlation_id)
                   VALUES (%s, 1, 'created', %s, gen_random_uuid()) RETURNING id""",
                (ticket, '["legacy"]' if legacy_array else '{"attempt":1}'),
            ).fetchone()[0]
        with Database(settings.runtime()) as database:
            assert not database.ready()
            with database.lock_connection() as runtime:
                rejected(runtime, errors.InsufficientPrivilege, "SELECT * FROM assets FOR UPDATE")
                rejected(
                    runtime, errors.InsufficientPrivilege, "SELECT audit_details FROM ticket_events"
                )
            thread = {"configurable": {"thread_id": f"intake/{uuid4()}", "checkpoint_ns": ""}}
            saved = database.saver.put(thread, empty_checkpoint(), {"step": 1}, {})

        for _ in range(2):
            initialize(settings)
            with Database(settings.runtime()) as database, Session(database.engine) as session:
                assert database.ready()
                assert database.saver.get_tuple(saved).metadata["step"] == 1
                event = session.get(TicketEvent, event_id)
                assert event.ticket_id == ticket
                assert event.audit_details == (["legacy"] if legacy_array else {"attempt": 1})
                with database.lock_connection() as runtime:
                    assert runtime.execute("SELECT id FROM assets FOR UPDATE").fetchone() == (
                        ASSET,
                    )
                    rejected(runtime, errors.InsufficientPrivilege, "UPDATE assets SET id = id")
                    rejected(
                        runtime,
                        errors.CheckViolation,
                        """
                        INSERT INTO ticket_events (ticket_id, rev, action, audit_details, correlation_id)
                        VALUES (%s, 1, 'created', '[]', gen_random_uuid())
                    """,
                        (ticket,),
                    )
        with settings.connect() as db:
            assert db.execute("""
                SELECT convalidated FROM pg_constraint
                WHERE conrelid = 'ticket_events'::regclass AND conname = 'ck_event_audit_object'
            """).fetchone() == (not legacy_array,)


def rejected(db, error, query, params=()):
    with pytest.raises(error), db.transaction():
        db.execute(query, params)


def test_relationships_and_roles(owner):
    rejected(owner, errors.CheckViolation, "UPDATE users SET manager_id = id")
    rejected(
        owner, errors.CheckViolation, "INSERT INTO user_roles VALUES (%s, 'manager')", (MANAGER,)
    )
    rejected(
        owner, errors.UniqueViolation, "INSERT INTO user_roles VALUES (%s, 'support')", (SUPPORT,)
    )
    owner.execute("INSERT INTO user_roles VALUES (%s, 'approver')", (SUPPORT,))
    owner.execute(
        "INSERT INTO applications (name, active, owner_id) VALUES ('Reports', true, %s)", (MANAGER,)
    )
    rejected(owner, errors.ForeignKeyViolation, "UPDATE applications SET owner_id = %s", (uuid4(),))
    rejected(owner, errors.CheckViolation, "UPDATE users SET login = upper(login)")


def test_turn_draft_and_message_integrity(owner):
    first, second, turn = uuid4(), uuid4(), uuid4()
    for conversation in (first, second):
        owner.execute(
            "INSERT INTO conversations (id, requester_id) VALUES (%s, %s)",
            (conversation, REQUESTER),
        )
    owner.execute(
        "INSERT INTO intake_turns (conversation_id, turn_id, deadline_at) VALUES (%s, %s, now())",
        (first, turn),
    )
    draft = """
        INSERT INTO intake_drafts (conversation_id, turn_id, version, phase,
            validated_fields, missing_fields, evidence_refs)
        VALUES (%s, %s, %s, 'ready_to_submit', '{}', '[]', '[]')
    """
    message = """
        INSERT INTO messages (conversation_id, turn_id, position, sequence, speaker, display_text, citations)
        VALUES (%s, %s, %s, %s, 'requester', 'Headset', '[]')
    """
    rejected(owner, errors.ForeignKeyViolation, draft, (second, turn, 1))
    rejected(owner, errors.ForeignKeyViolation, message, (second, turn, 0, 1))
    rejected(owner, errors.CheckViolation, draft, (first, turn, 0))
    owner.execute(draft, (first, turn, 1))
    owner.execute(message, (first, turn, 0, 1))
    rejected(owner, errors.UniqueViolation, message, (first, turn, 0, 2))
    rejected(owner, errors.UniqueViolation, message, (first, turn, 1, 1))

    ticket = """
        INSERT INTO tickets (requester_id, conversation_id, draft_version, category, status, current_rev, version)
        VALUES (%s, %s, %s, 'equipment', 'Pending approval', 1, 1)
    """
    for params in [
        (SUPPORT, first, 1),
        (REQUESTER, first, 2),
        (REQUESTER, first, None),
        (REQUESTER, None, 1),
    ]:
        rejected(owner, errors.ForeignKeyViolation, ticket, params)
    owner.execute(ticket, (REQUESTER, first, 1))
    rejected(owner, errors.UniqueViolation, ticket, (REQUESTER, first, 1))
    rejected(
        owner, errors.ForeignKeyViolation, "SET CONSTRAINTS fk_ticket_current_revision IMMEDIATE"
    )
    rejected(owner, errors.CheckViolation, "UPDATE tickets SET support_id = requester_id")


def create_ticket(db, category="equipment"):
    return db.execute(
        """INSERT INTO tickets (requester_id, category, status, current_rev, version)
           VALUES (%s, %s, 'Pending approval', 1, 1) RETURNING id""",
        (REQUESTER, category),
    ).fetchone()[0]


REVISION = """
    INSERT INTO revisions (ticket_id, rev, author_id, category, item_id, quantity, app_id, level,
                           justification, priority, policy_version, response_due_at, disposition_due_at)
    VALUES (%s, 1, %s, %s, %s, %s, %s, %s, %s, 'P4', 'v1', now(), now())
"""


def equipment_ticket(db):
    ticket = create_ticket(db)
    db.execute(REVISION, (ticket, REQUESTER, "equipment", HEADSET, 1, None, None, "Calls"))
    db.execute("SET CONSTRAINTS fk_ticket_current_revision IMMEDIATE")
    return ticket


def test_revision_integrity(owner):
    ticket = create_ticket(owner)
    for quantity, reason in [(0, "test"), (6, "test"), (None, "test"), (1, " \t"), (1, None)]:
        rejected(
            owner,
            errors.CheckViolation,
            REVISION,
            (ticket, REQUESTER, "equipment", HEADSET, quantity, None, None, reason),
        )
    rejected(
        owner,
        errors.CheckViolation,
        REVISION,
        (ticket, REQUESTER, "equipment", HEADSET, 1, None, "edit", "test"),
    )
    owner.execute(REVISION, (ticket, REQUESTER, "equipment", HEADSET, 1, None, None, "Calls"))
    rejected(owner, errors.CheckViolation, "UPDATE revisions SET quantity = 2")
    rejected(owner, errors.CheckViolation, "DELETE FROM revisions")
    software = create_ticket(owner, "software")
    rejected(
        owner,
        errors.ForeignKeyViolation,
        REVISION,
        (software, REQUESTER, "equipment", HEADSET, 1, None, None, "test"),
    )
    rejected(
        owner,
        errors.CheckViolation,
        REVISION,
        (software, REQUESTER, "software", None, None, None, None, None),
    )
    owner.execute(
        """INSERT INTO revisions (ticket_id, rev, author_id, category, product, symptoms,
                                  attempted_steps, source_ids, priority, policy_version,
                                  response_due_at, disposition_due_at)
           VALUES (%s, 1, %s, 'software', 'Calendar', 'Blank page', '[]', '[]', 'P3', 'v1', now(), now())""",
        (software, REQUESTER),
    )
    owner.execute("SET CONSTRAINTS fk_ticket_current_revision IMMEDIATE")


def test_approval_history(owner):
    ticket = equipment_ticket(owner)
    approval = """
        INSERT INTO approvals (ticket_id, rev, approver_id, decision, reason, decided_at)
        VALUES (%s, 1, %s, %s, %s, now())
    """
    rejected(owner, errors.CheckViolation, approval, (ticket, MANAGER, "rejected", " "))
    rejected(owner, errors.ForeignKeyViolation, approval, (uuid4(), MANAGER, "approved", None))
    owner.execute(approval, (ticket, MANAGER, "approved", None))
    rejected(owner, errors.UniqueViolation, approval, (ticket, MANAGER, "approved", None))
    rejected(owner, errors.CheckViolation, "UPDATE approvals SET rev = 2")
    rejected(
        owner, errors.CheckViolation, "UPDATE approvals SET decision = 'rejected', reason = 'late'"
    )
    owner.execute("UPDATE approvals SET invalidated_at = now()")
    owner.execute(
        "INSERT INTO approvals (ticket_id, rev, approver_id, decision) VALUES (%s, 1, %s, 'pending')",
        (ticket, MANAGER),
    )
    rejected(
        owner,
        errors.CheckViolation,
        """
        UPDATE approvals SET decision = 'approved', decided_at = now(), invalidated_at = now()
        WHERE decision = 'pending'
    """,
    )
    owner.execute("UPDATE approvals SET invalidated_at = now() WHERE decision = 'pending'")
    owner.execute(approval, (ticket, MANAGER, "rejected", "Out of scope"))


def test_allocation_integrity(owner):
    ticket = equipment_ticket(owner)
    other_item = owner.execute(
        "INSERT INTO equipment_items (normalized_name, active) VALUES ('other', true) RETURNING id"
    ).fetchone()[0]
    other_asset = owner.execute(
        "INSERT INTO assets (asset_tag, item_id) VALUES ('OTHER', %s) RETURNING id", (other_item,)
    ).fetchone()[0]
    allocate = """
        INSERT INTO equipment_allocations (ticket_id, rev, requester_id, asset_id, item_id)
        VALUES (%s, 1, %s, %s, %s)
    """
    for params in [
        (ticket, SUPPORT, ASSET, HEADSET),
        (ticket, REQUESTER, other_asset, HEADSET),
        (ticket, REQUESTER, other_asset, other_item),
    ]:
        rejected(owner, errors.ForeignKeyViolation, allocate, params)
    valid = (ticket, REQUESTER, ASSET, HEADSET)
    owner.execute(allocate, valid)
    rejected(owner, errors.UniqueViolation, allocate, valid)


def test_entitlement_integrity(owner):
    app = owner.execute(
        "INSERT INTO applications (name, active) VALUES ('Reports', true) RETURNING id"
    ).fetchone()[0]
    first, second = create_ticket(owner, "access"), create_ticket(owner, "access")
    grant = """
        INSERT INTO access_grants (ticket_id, rev, requester_id, app_id, level)
        VALUES (%s, 1, %s, %s, %s)
    """
    for ticket in (first, second):
        owner.execute(REVISION, (ticket, REQUESTER, "access", None, None, app, "edit", "Reports"))
    rejected(owner, errors.ForeignKeyViolation, grant, (first, SUPPORT, app, "edit"))
    rejected(owner, errors.ForeignKeyViolation, grant, (first, REQUESTER, app, "read_only"))
    owner.execute(grant, (first, REQUESTER, app, "edit"))
    rejected(owner, errors.UniqueViolation, grant, (second, REQUESTER, app, "edit"))


def test_knowledge_and_receipts(owner):
    document = """
        INSERT INTO kb_documents (slug, version, title, audience, active, content_hash, embedding_model)
        VALUES ('guide', %s, 'Guide', 'employees', true, 'fixture', 'mock') RETURNING id
    """
    doc_id = owner.execute(document, (1,)).fetchone()[0]
    rejected(owner, errors.UniqueViolation, document, (2,))
    chunk = """
        INSERT INTO kb_chunks (document_id, ordinal, section, text, embedding)
        VALUES (%s, 0, 'Intro', 'Guide', array_fill(1.0::real, ARRAY[%s])::vector)
    """
    rejected(owner, errors.DataException, chunk, (doc_id, 3))
    owner.execute(chunk, (doc_id, 1536))
    receipt = """
        INSERT INTO command_receipts (principal_key, operation, idempotency_key, input_digest,
                                      resource_id, http_status, response_snapshot)
        VALUES ('system', 'test', 'repeat', 'input', gen_random_uuid(), 200, '{}')
    """
    owner.execute(receipt)
    rejected(owner, errors.UniqueViolation, receipt)
    for snapshot in ('{"display_text":"private"}', '{"result_code":{"details":"private"}}'):
        rejected(
            owner,
            errors.CheckViolation,
            "UPDATE command_receipts SET response_snapshot = %s",
            (snapshot,),
        )
    rejected(
        owner, errors.CheckViolation, "INSERT INTO daily_model_usage VALUES (current_date, -1, 0)"
    )


def test_runtime_privileges(postgres):
    with psycopg.connect(str(postgres.runtime().database_url)) as runtime:
        assert runtime.execute("SELECT current_user").fetchone() == ("desk_runtime",)
        assert runtime.execute("SELECT count(*) FROM users").fetchone() == (3,)
        for query in (
            "CREATE TABLE unauthorized (id int)",
            "CREATE TEMP TABLE unauthorized (id int)",
            "CREATE SCHEMA unauthorized",
            "CREATE TABLE checkpoints.unauthorized (id int)",
            "ALTER TABLE users ADD COLUMN unauthorized int",
            "CREATE ROLE unauthorized",
            "CREATE EXTENSION hstore",
            "UPDATE users SET active = false",
            "DELETE FROM user_roles",
            "DELETE FROM revisions",
            "UPDATE revisions SET rev = 2",
            "DELETE FROM ticket_events",
            "UPDATE ticket_events SET action = 'created'",
            "TRUNCATE ticket_events",
            "DROP TABLE ticket_events",
            "ALTER TABLE users DISABLE TRIGGER protect_reference_data",
            "ALTER ROLE desk_runtime CREATEROLE",
            "DELETE FROM alembic_version",
            "DELETE FROM checkpoints.checkpoint_migrations",
            "UPDATE approvals SET approver_id = gen_random_uuid()",
            "DELETE FROM equipment_allocations",
        ):
            rejected(runtime, errors.InsufficientPrivilege, query)


@pytest.fixture
def access_catalog(postgres):
    with postgres.connect() as db:
        app_id = db.execute(
            "INSERT INTO applications (name, active, owner_id) VALUES ('Reports', true, %s) RETURNING id",
            (MANAGER,),
        ).fetchone()[0]
        db.execute("INSERT INTO access_rules VALUES (%s, 'edit', 'Operations')", (app_id,))
    try:
        yield
    finally:
        with postgres.connect() as db:
            db.execute("DELETE FROM access_rules WHERE app_id = %s", (app_id,))
            db.execute("DELETE FROM applications WHERE id = %s", (app_id,))


@pytest.mark.parametrize(
    ("table", "key"),
    [
        ("users", "id"),
        ("user_roles", "user_id"),
        ("applications", "id"),
        ("access_rules", "app_id"),
        ("equipment_items", "id"),
        ("assets", "id"),
    ],
)
def test_runtime_locks_read_only_rows(postgres, access_catalog, owner, table, key):
    # Table and column names come exclusively from the fixed cases above.
    with psycopg.connect(str(postgres.runtime().database_url)) as runtime:
        columns = runtime.execute(
            """SELECT column_name FROM information_schema.column_privileges
               WHERE table_schema = 'public' AND table_name = %s
                 AND grantee = current_user AND privilege_type = 'UPDATE'""",
            (table,),
        ).fetchall()
        assert columns == [(key,)]
        for mode in ("SHARE", "UPDATE"):
            with runtime.transaction(force_rollback=True):
                assert runtime.execute(f"SELECT * FROM {table} FOR {mode}").fetchall()
                rejected(owner, errors.LockNotAvailable, f"SELECT * FROM {table} FOR UPDATE NOWAIT")

        for query in (
            f"UPDATE {table} SET {key} = gen_random_uuid()",
            f"INSERT INTO {table} DEFAULT VALUES",
            f"DELETE FROM {table}",
            f"TRUNCATE {table} CASCADE",
        ):
            rejected(runtime, errors.InsufficientPrivilege, query)
    assert owner.execute(f"UPDATE {table} SET {key} = {key}").rowcount > 0


def test_runtime_ticket_requires_source_and_supports_history(postgres):
    with Database(postgres.runtime()) as database, Session(database.engine) as session:
        db = session.connection().connection.driver_connection
        db.execute("SELECT 1")  # Keep the following negative cases in savepoints.
        with pytest.raises(errors.CheckViolation), db.transaction():
            create_ticket(db)
        conversation, turn = uuid4(), uuid4()
        db.execute(
            "INSERT INTO conversations (id, requester_id) VALUES (%s, %s)",
            (conversation, REQUESTER),
        )
        db.execute(
            "INSERT INTO intake_turns (conversation_id, turn_id, deadline_at) VALUES (%s, %s, now())",
            (conversation, turn),
        )
        db.execute(
            """INSERT INTO intake_drafts (conversation_id, version, phase, validated_fields,
                                          missing_fields, evidence_refs, turn_id)
               VALUES (%s, 1, 'ready_to_submit', '{}', '[]', '[]', %s)""",
            (conversation, turn),
        )
        ticket = db.execute(
            """INSERT INTO tickets (requester_id, conversation_id, draft_version, category,
                                    status, current_rev, version)
               VALUES (%s, %s, 1, 'equipment', 'Pending approval', 1, 1) RETURNING id""",
            (REQUESTER, conversation),
        ).fetchone()[0]
        db.execute(REVISION, (ticket, REQUESTER, "equipment", HEADSET, 1, None, None, "Calls"))
        db.execute("SET CONSTRAINTS ALL IMMEDIATE")
        append_event = """
            INSERT INTO ticket_events (ticket_id, rev, action, audit_details, correlation_id)
            VALUES (%s, 1, 'created', %s, gen_random_uuid()) RETURNING id
        """
        for invalid in ("null", "[]", "42", '"text"'):
            rejected(db, errors.CheckViolation, append_event, (ticket, invalid))
        event_id = db.execute(append_event, (ticket, '{"attempt":1}')).fetchone()[0]
        event = session.scalars(select(TicketEvent).where(TicketEvent.id == event_id)).one()
        assert event.action == "created"
        assert event.audit_details == {"attempt": 1}
        assert db.execute(
            "SELECT audit_details FROM ticket_events WHERE ticket_id = %s AND rev = 1", (ticket,)
        ).fetchone() == ({"attempt": 1},)
        for query in (
            "UPDATE ticket_events SET audit_details = '{}' WHERE id = %s",
            "DELETE FROM ticket_events WHERE id = %s",
        ):
            rejected(db, errors.InsufficientPrivilege, query, (event_id,))


def test_saver_round_trip(postgres):
    config = {"configurable": {"thread_id": f"intake/{uuid4()}", "checkpoint_ns": ""}}
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = {"draft": {"version": 1}}
    checkpoint["channel_versions"] = {"draft": "1"}
    with Database(postgres.runtime()) as writer:
        saved = writer.saver.put(config, checkpoint, {"step": 1}, {"draft": "1"})
        writer.saver.put_writes(saved, [("answer", "ok")], "fixture")
    with Database(postgres.runtime()) as reader:
        loaded = reader.saver.get_tuple(saved)
        assert loaded.checkpoint["channel_values"] == {"draft": {"version": 1}}
        assert loaded.pending_writes == [("fixture", "answer", "ok")]
        with reader.lock_connection() as db:
            assert db.autocommit
            assert db.execute("SELECT current_user").fetchone() == ("desk_runtime",)
        assert db.closed


def test_saver_replaces_dead_connection(postgres):
    with Database(postgres.runtime()) as database:
        with database.saver_pool.connection() as connection:
            old_pid = connection.info.backend_pid
        with postgres.connect() as owner:
            assert owner.execute(
                "SELECT pg_terminate_backend(%s, 2000)", (old_pid,)
            ).fetchone() == (True,)
        with database.saver_pool.connection() as replacement:
            assert replacement.info.backend_pid != old_pid
            assert replacement.execute("SELECT current_schema").fetchone() == {
                "current_schema": "checkpoints"
            }


def test_engine_disposed_even_if_pool_close_fails(postgres, monkeypatch):
    database = Database(postgres.runtime())
    dispose = Mock(wraps=database.engine.dispose)
    monkeypatch.setattr(database.engine, "dispose", dispose)
    monkeypatch.setattr(
        database.saver_pool, "close", Mock(side_effect=RuntimeError("close failed"))
    )
    with pytest.raises(RuntimeError, match="close failed"):
        database.close()
    dispose.assert_called_once_with()


def test_real_readiness(monkeypatch, postgres):
    monkeypatch.setenv("DATABASE_URL", str(postgres.runtime().database_url))
    with TestClient(create_app()) as client:
        assert client.get("/api/health/ready").status_code == 200
        with postgres.connect(autocommit=True) as db:
            head = db.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            db.execute("UPDATE alembic_version SET version_num = 'missing'")
            try:
                assert client.get("/api/health/ready").status_code == 503
            finally:
                db.execute("UPDATE alembic_version SET version_num = %s", (head,))
            db.execute("DELETE FROM checkpoints.checkpoint_migrations WHERE v = 1")
            try:
                assert client.get("/api/health/ready").status_code == 503
            finally:
                db.execute("INSERT INTO checkpoints.checkpoint_migrations VALUES (1)")
        assert client.get("/api/health/ready").status_code == 200
