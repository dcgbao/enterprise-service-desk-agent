"""One-off database provisioning for local Compose and the ECS init task."""

from contextlib import contextmanager
from typing import Self

import psycopg
from alembic import command
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app.config import RDS_CA_PATH, Settings
from app.db.connections import SAVER_OPTIONS, Database, migration_config


class InitSettings(BaseSettings):
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    pghost: str = Field(min_length=1)
    pgport: int = Field(ge=1, le=65535)
    pgdatabase: str = Field(min_length=1)
    pguser: str
    pgpassword: SecretStr = Field(min_length=1)
    pgsslmode: str = "disable"
    pgsslrootcert: str | None = None
    pggssencmode: str = "disable"
    runtime_database_url: SecretStr

    def runtime(self) -> Settings:
        return Settings(
            database_url=self.runtime_database_url.get_secret_value(),
            rds_endpoint=self.pghost if self.pguser == "desk_init" else None,
        )

    @model_validator(mode="after")
    def validate_pair(self) -> Self:
        runtime = conninfo_to_dict(str(self.runtime().database_url))
        if (
            self.pguser not in {"desk", "desk_init"}
            or "," in self.pghost
            or runtime["host"] != self.pghost
            or int(runtime.get("port", 5432)) != self.pgport
            or runtime["dbname"] != self.pgdatabase
            or runtime["password"] == self.pgpassword.get_secret_value()
        ):
            raise ValueError("Expected separate credentials for the same database")
        if self.pguser == "desk_init" and (
            self.pgsslmode != "verify-full"
            or self.pgsslrootcert != RDS_CA_PATH
            or self.pggssencmode != "disable"
        ):
            raise ValueError("Initialization requires verified RDS TLS")
        return self

    def connect(self, **kwargs) -> psycopg.Connection:
        return psycopg.connect(
            host=self.pghost,
            port=self.pgport,
            dbname=self.pgdatabase,
            user=self.pguser,
            password=self.pgpassword.get_secret_value(),
            sslmode=self.pgsslmode,
            sslrootcert=self.pgsslrootcert,
            gssencmode=self.pggssencmode,
            connect_timeout=5,
            **kwargs,
        )


@contextmanager
def owner_engine(settings: InitSettings):
    engine = create_engine(
        "postgresql+psycopg://",
        creator=lambda: settings.connect(options="-c search_path=public -c timezone=UTC"),
        poolclass=NullPool,
        hide_parameters=True,
    )
    try:
        yield engine
    finally:
        engine.dispose()


def grant_runtime(connection: psycopg.Connection, settings: InitSettings) -> None:
    role = connection.execute("""
        SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
               OR EXISTS (SELECT FROM pg_auth_members WHERE member = pg_roles.oid)
        FROM pg_roles WHERE rolname = 'desk_runtime'
    """).fetchone()
    if role is None:
        connection.execute("CREATE ROLE desk_runtime LOGIN")
    elif role[0]:
        raise RuntimeError("Unexpected privileged runtime role")

    runtime = conninfo_to_dict(str(settings.runtime().database_url))
    # libpq encrypts the password on the client before issuing ALTER ROLE.
    connection.pgconn.change_password(b"desk_runtime", runtime["password"].encode())
    database = sql.Identifier(settings.pgdatabase)
    connection.execute(
        sql.SQL("REVOKE CREATE, TEMP ON DATABASE {} FROM PUBLIC, desk_runtime").format(database)
    )
    connection.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO desk_runtime").format(database))
    connection.execute("""
        REVOKE CREATE ON SCHEMA public FROM PUBLIC, desk_runtime;
        REVOKE ALL ON SCHEMA checkpoints FROM PUBLIC, desk_runtime;
        REVOKE ALL ON ALL TABLES IN SCHEMA public, checkpoints FROM desk_runtime;
        GRANT USAGE ON SCHEMA public, checkpoints TO desk_runtime;

        GRANT SELECT ON alembic_version, checkpoints.checkpoint_migrations,
            users, user_roles, equipment_items, assets, applications, access_rules,
            kb_documents, kb_chunks TO desk_runtime;

        -- FOR SHARE and FOR UPDATE need one updatable column per locked table.
        -- Migration 0002 blocks actual runtime UPDATE statements on all six.
        GRANT UPDATE (id) ON users, applications, equipment_items, assets TO desk_runtime;
        GRANT UPDATE (user_id) ON user_roles TO desk_runtime;
        GRANT UPDATE (app_id) ON access_rules TO desk_runtime;

        GRANT SELECT, INSERT, DELETE ON sessions TO desk_runtime;
        GRANT SELECT, INSERT ON intake_drafts, messages, revisions, command_receipts,
            equipment_allocations, access_grants, approvals, conversations, tickets TO desk_runtime;
        GRANT SELECT, INSERT, UPDATE ON intake_turns, daily_model_usage TO desk_runtime;
        GRANT UPDATE (next_sequence) ON conversations TO desk_runtime;
        GRANT UPDATE (status, current_rev, version, support_id, fulfillment_started_at, updated_at)
            ON tickets TO desk_runtime;
        GRANT UPDATE (decision, reason, decided_at, invalidated_at, workflow_consumed_at)
            ON approvals TO desk_runtime;
        -- Reconciliation needs the complete event. User-facing DTOs must omit audit_details.
        GRANT SELECT, INSERT ON ticket_events TO desk_runtime;

        GRANT SELECT, INSERT, UPDATE ON checkpoints.checkpoints, checkpoints.checkpoint_writes
            TO desk_runtime;
        GRANT SELECT, INSERT ON checkpoints.checkpoint_blobs TO desk_runtime;
    """)


def initialize(settings: InitSettings) -> None:
    # Hold a session lock across the transactional DDL and the saver's concurrent indexes.
    with settings.connect(autocommit=True, options="-c search_path=public") as owner:
        owner.execute("SELECT pg_advisory_lock(hashtext('desk.initialize'))")
        with owner_engine(settings) as engine, engine.begin() as connection:
            connection.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
            connection.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS checkpoints")
            config = migration_config()
            config.attributes["connection"] = connection
            command.upgrade(config, "head")

        with settings.connect(
            autocommit=True, row_factory=dict_row, prepare_threshold=0, options=SAVER_OPTIONS
        ) as saver_connection:
            PostgresSaver(saver_connection).setup()

        with owner.transaction():
            grant_runtime(owner, settings)

        with Database(settings.runtime()) as database:
            if not database.ready():
                raise RuntimeError("Database migrations incomplete")


if __name__ == "__main__":
    try:
        initialize(InitSettings())
    except Exception as error:  # noqa: BLE001 - never send driver details to task logs
        raise SystemExit(
            f"Database initialization failed ({type(error).__name__}). Check credentials, TLS and migrations."
        ) from None
    print("Database initialization complete.")
