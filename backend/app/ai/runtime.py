"""Shared admission, tracing and dedicated session locks for synchronous graphs."""

import json
import logging
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import BoundedSemaphore
from time import monotonic
from uuid import UUID

import psycopg
from langchain_core.globals import get_debug, get_verbose
from langsmith import tracing_context

from app.db.connections import Database
from app.services.authorization import Conflict

_SLOTS = BoundedSemaphore(2)
logger = logging.getLogger(__name__)


class Busy(Exception):
    """The API process is already running two graphs."""


class UnsafeTracing(Exception):
    """Graph inputs must stay out of debug output."""


def report(node: str, outcome: str, correlation_id: UUID, started: float):
    logger.log(
        logging.INFO if outcome == "success" else logging.WARNING,
        json.dumps(
            {
                "timestamp": datetime.now(UTC).isoformat(),
                "node": node,
                "duration_ms": round((monotonic() - started) * 1000),
                "outcome": outcome,
                "error_class": None if outcome == "success" else outcome,
                "correlation_id": str(correlation_id),
            }
        )
    )


@contextmanager
def graph_lock(database: Database, thread: str):
    if not _SLOTS.acquire(blocking=False):
        raise Busy
    try:
        with database.lock_connection() as connection:
            acquired = connection.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (thread,)
            ).fetchone()[0]
            if not acquired:
                raise Conflict
            try:
                if get_debug() or get_verbose():
                    raise UnsafeTracing
                with tracing_context(enabled=False):
                    yield {"configurable": {"thread_id": thread}, "recursion_limit": 16}
            finally:
                try:
                    unlocked = connection.execute(
                        "SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (thread,)
                    ).fetchone()[0]
                except psycopg.Error:
                    unlocked = False
                if not unlocked:
                    # Closing the dedicated session releases any remaining lock.
                    # Preserve the workflow's result or its original exception.
                    logger.warning("Unable to release advisory lock explicitly during cleanup")
    finally:
        _SLOTS.release()


def waiting(snapshot, node: str, reference: dict) -> bool:
    return (
        snapshot.next == (node,)
        and len(snapshot.interrupts) == 1
        and snapshot.interrupts[0].value == reference
        and all(snapshot.values.get(k) == v for k, v in reference.items())
    )
