from unittest.mock import MagicMock

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://desk_runtime:fixture@database/desk")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with TestClient(create_app()) as client:
        yield client


def test_liveness_does_not_contact_postgres(client, monkeypatch):
    connect = MagicMock(side_effect=psycopg.OperationalError("unreachable"))
    monkeypatch.setattr(client.app.state.database, "ready", connect)
    response = client.get("/api/health/live")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"status": "ok"}
    connect.assert_not_called()


def test_readiness_probes_postgres(client, monkeypatch):
    ready = MagicMock(return_value=True)
    monkeypatch.setattr(client.app.state.database, "ready", ready)
    response = client.get("/api/health/ready")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"status": "ok"}
    ready.assert_called_once_with()


@pytest.mark.parametrize(
    "error", [None, psycopg.OperationalError("secret"), psycopg.errors.QueryCanceled("secret")]
)
def test_readiness_failure_hides_database_details(client, monkeypatch, error):
    ready = MagicMock(return_value=False, side_effect=error)
    monkeypatch.setattr(client.app.state.database, "ready", ready)
    response = client.get("/api/health/ready")
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"status": "unavailable"}
