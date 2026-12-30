from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from threading import BoundedSemaphore

import psycopg
from alembic.config import Config
from alembic.script import ScriptDirectory
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from sqlalchemy import create_engine, text

from app.config import Settings

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
CHECKOUT_SECONDS = 2
SAVER_OPTIONS = "-c search_path=checkpoints -c timezone=UTC"


def migration_config() -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    return config


class Database:
    """Per-process connections. Opening the pools never runs migrations."""

    def __init__(self, settings: Settings):
        self._dsn = str(settings.database_url)
        self._lock_slots = BoundedSemaphore(2)
        self.engine = create_engine(
            "postgresql+psycopg://",
            creator=self._connect,
            pool_size=6,
            max_overflow=0,
            pool_timeout=CHECKOUT_SECONDS,
            pool_pre_ping=True,
            hide_parameters=True,
        )
        self.saver_pool = ConnectionPool(
            self._dsn,
            kwargs={
                "autocommit": True,
                "prepare_threshold": 0,
                "row_factory": dict_row,
                "connect_timeout": CHECKOUT_SECONDS,
                "options": SAVER_OPTIONS + " -c statement_timeout=3000",
            },
            min_size=0,
            max_size=2,
            check=ConnectionPool.check_connection,
            timeout=CHECKOUT_SECONDS,
            open=False,
        )
        self._head = ScriptDirectory.from_config(migration_config()).get_current_head()

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(
            self._dsn,
            connect_timeout=CHECKOUT_SECONDS,
            options="-c search_path=public -c timezone=UTC",
        )

    @contextmanager
    def lock_connection(self) -> Iterator[psycopg.Connection]:
        # Session-level advisory locks must never escape into a connection pool.
        if not self._lock_slots.acquire(timeout=CHECKOUT_SECONDS):
            raise TimeoutError("No dedicated lock connection available")
        try:
            # No transaction cleanup runs when a dedicated session has dropped.
            with closing(self._connect()) as connection:
                connection.autocommit = True
                yield connection
        finally:
            self._lock_slots.release()

    def ready(self) -> bool:
        with self.engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout = 2000")
            return (
                connection.scalar(
                    text("""
                    SELECT (SELECT version_num FROM public.alembic_version) = :head
                       AND (SELECT array_agg(v ORDER BY v)
                            FROM checkpoints.checkpoint_migrations) = CAST(:versions AS integer[])
                       AND EXISTS (SELECT FROM pg_extension WHERE extname = 'vector')
                """),
                    {"head": self._head, "versions": list(range(len(PostgresSaver.MIGRATIONS)))},
                )
                is True
            )

    def __enter__(self):
        try:
            self.saver_pool.open()
            self.saver = PostgresSaver(self.saver_pool)
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc_info):
        self.close()

    def close(self) -> None:
        try:
            self.saver_pool.close()
        finally:
            self.engine.dispose()
