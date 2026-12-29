from unittest.mock import MagicMock

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.api import health
from app.main import create_app


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:test@database/desk")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with TestClient(create_app()) as client:
        yield client


def test_liveness_does_not_contact_postgres(client, monkeypatch):
    connect = MagicMock(side_effect=psycopg.OperationalError("unreachable"))
    monkeypatch.setattr(health.psycopg, "connect", connect)
    response = client.get("/api/health/live")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"status": "ok"}
    connect.assert_not_called()


def test_readiness_probes_postgres(client, monkeypatch):
    connect = MagicMock()
    monkeypatch.setattr(health.psycopg, "connect", connect)
    response = client.get("/api/health/ready")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"status": "ok"}
    connect.return_value.__enter__.return_value.execute.assert_called_once_with("SELECT 1")
    connect.assert_called_once_with(
        "postgresql://test:test@database/desk",
        connect_timeout=2,
        options="-c statement_timeout=2000",
        autocommit=True,
    )


@pytest.mark.parametrize("failure_at", ["connect", "execute"])
def test_readiness_failure_hides_database_details(client, monkeypatch, failure_at):
    connect = MagicMock()
    if failure_at == "connect":
        connect.side_effect = psycopg.OperationalError("secret")
    else:
        connection = connect.return_value.__enter__.return_value
        connection.execute.side_effect = psycopg.errors.QueryCanceled("secret")
    monkeypatch.setattr(health.psycopg, "connect", connect)
    response = client.get("/api/health/ready")
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"status": "unavailable"}
