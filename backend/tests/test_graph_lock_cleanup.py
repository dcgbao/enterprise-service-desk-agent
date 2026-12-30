"""Dedicated graph lock connections fail safely during release."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import psycopg
import pytest

from app.ai.runtime import graph_lock


def fake_database(connection):
    @contextmanager
    def lock_connection():
        try:
            yield connection
        finally:
            connection.close()

    return SimpleNamespace(lock_connection=lock_connection)


@pytest.mark.parametrize("workflow_fails", [False, True])
def test_dropped_advisory_unlock_preserves_body_result(workflow_fails, caplog):
    connection = Mock()
    connection.execute.side_effect = [
        Mock(**{"fetchone.return_value": (True,)}),
        psycopg.OperationalError("private driver sentinel"),
    ]
    database = fake_database(connection)

    def invoke():
        with graph_lock(database, "approval/fixture"):
            if workflow_fails:
                raise ValueError("workflow sentinel")
            return "committed"

    if workflow_fails:
        with pytest.raises(ValueError, match="workflow sentinel"):
            invoke()
    else:
        assert invoke() == "committed"
    connection.close.assert_called_once()
    assert "Unable to release advisory lock" in caplog.text
    assert "private driver sentinel" not in caplog.text


def test_advisory_acquire_failure_propagates_without_running_graph():
    connection = Mock()
    connection.execute.side_effect = psycopg.OperationalError("acquire failed")
    with (
        pytest.raises(psycopg.OperationalError, match="acquire failed"),
        graph_lock(fake_database(connection), "approval/fixture"),
    ):
        pytest.fail("Acquire failed but graph was allowed to run")
    connection.close.assert_called_once()
    connection.execute.assert_called_once()
