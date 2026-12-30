"""API security tests with a disposable database and real runtime grants."""

import json
import secrets
from io import StringIO
from typing import Annotated
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi import Depends, HTTPException, Request
from fastapi.testclient import TestClient
from postgres_fixture import disposable_postgres
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.auth import current_actor
from app.db import sessions
from app.db.demo_password import ACCOUNTS, read_password, set_password
from app.db.initialize import initialize
from app.db.models import Approval, Ticket
from app.db.seed import HEADSET, MANAGER, REQUESTER, SUPPORT, seed
from app.db.sessions import digest
from app.main import create_app
from app.services.authorization import (
    Actor,
    Conflict,
    Inaccessible,
    Role,
    assigned_approvals,
    owned_conversations,
    requester_tickets,
    require_decision,
    require_support_action,
    support_tickets,
)
from app.services.credentials import dummy_hash

ORIGIN = "http://127.0.0.1:3000"
LOGIN = "/api/auth/login"
ME = "/api/auth/me"
LOGOUT = "/api/auth/logout"
COOKIE = "desk_session"


@pytest.fixture(scope="module")
def postgres():
    with disposable_postgres() as settings:
        initialize(settings)
        seed(settings)
        yield settings


@pytest.fixture(scope="module")
def passwords(postgres):
    values = {login: secrets.token_urlsafe(24) for login in ACCOUNTS}
    for login, value in values.items():
        set_password(postgres, login, value)
    seed(postgres)
    return values


def add_test_routes(app):
    # Exercise the actual dependencies without shipping business endpoints.
    @app.get("/probe")
    def queue(request: Request, actor: Annotated[Actor, Depends(current_actor)]):
        with Session(request.app.state.database.engine) as db:
            return {
                name: [row.id for row in db.scalars(scope(actor))]
                for name, scope in (
                    ("own", requester_tickets),
                    ("assigned", support_tickets),
                    ("approvals", assigned_approvals),
                    ("conversations", owned_conversations),
                )
            }

    @app.post("/probe/support/{ticket_id}")
    def support(ticket_id: UUID, request: Request, actor: Annotated[Actor, Depends(current_actor)]):
        with Session(request.app.state.database.engine) as db:
            ticket = db.get(Ticket, ticket_id)
            if not ticket:
                raise Inaccessible
            require_support_action(actor, ticket, "complete", 1, 1)

    @app.post("/probe/approval/{approval_id}")
    def approval(
        approval_id: UUID,
        request: Request,
        actor: Annotated[Actor, Depends(current_actor)],
        revision: int = 1,
        version: int = 1,
    ):
        with Session(request.app.state.database.engine) as db, db.begin():
            require_decision(db, actor, approval_id, revision, version)

    @app.get("/probe/forbidden")
    def forbidden():
        raise HTTPException(403)


@pytest.fixture
def client(postgres, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", str(postgres.runtime().database_url))
    monkeypatch.setenv("BROWSER_ORIGIN", ORIGIN)
    app = create_app()
    add_test_routes(app)
    with TestClient(app, base_url=ORIGIN) as client:
        yield client


def sign_in(client, passwords, name="demo.requester", origin=ORIGIN):
    result = client.post(
        LOGIN,
        headers={"Origin": origin},
        json={"login": name, "password": passwords[name.strip().lower()]},
    )
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    return result.json()["csrf_token"]


def write_headers(csrf):
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf}


def test_missing_origin_configuration_only_serves_health(monkeypatch, postgres):
    monkeypatch.setenv("DATABASE_URL", str(postgres.runtime().database_url))
    monkeypatch.delenv("BROWSER_ORIGIN", raising=False)
    with TestClient(create_app()) as browser:
        assert browser.get(ME).status_code == 404
        assert browser.post(LOGIN, headers={"Origin": ORIGIN}, json={}).status_code == 403
        assert browser.get("/api/health/ready").status_code == 200


def test_dummy_hash_prepared_before_login(monkeypatch, postgres):
    monkeypatch.setenv("DATABASE_URL", str(postgres.runtime().database_url))
    monkeypatch.setenv("BROWSER_ORIGIN", ORIGIN)
    dummy_hash.cache_clear()
    with TestClient(create_app(), base_url=ORIGIN) as browser:
        assert dummy_hash.cache_info().currsize == 1
        result = browser.post(
            LOGIN,
            headers={"Origin": ORIGIN},
            json={"login": "unknown", "password": secrets.token_urlsafe()},
        )
        assert result.status_code == 401
        assert dummy_hash.cache_info().misses == 1
        assert dummy_hash.cache_info().hits == 1


def test_unknown_session_only_reads(client):
    statements = []
    engine = client.app.state.database.engine

    @event.listens_for(engine, "before_cursor_execute")
    def track_operation(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.split()[0].upper())

    try:
        client.cookies.set(COOKIE, secrets.token_urlsafe(32))
        assert client.get(ME).status_code == 401
        assert statements == ["SELECT"]
    finally:
        event.remove(engine, "before_cursor_execute", track_operation)


def last_log(caplog):
    return json.loads(next(r.message for r in reversed(caplog.records) if r.name == "app.main"))


@pytest.mark.parametrize("error", [psycopg.OperationalError, SQLAlchemyError])
def test_database_failure_is_sanitized(client, monkeypatch, caplog, error):
    marker = secrets.token_urlsafe()
    token = secrets.token_urlsafe(32)
    client.cookies.set(COOKIE, token)

    def fail(engine, session_token):
        raise error(f"postgresql://fixture:{marker}@db.invalid/desk {session_token}")

    monkeypatch.setattr(sessions, "resolve", fail)
    result = client.get(ME)
    assert result.status_code == 503 and result.json() == {"detail": "Service unavailable"}
    entry = last_log(caplog)
    assert entry["error_class"] == error.__name__
    assert entry["reason"] == "unavailable"
    assert entry["status"] == 503
    for value in (marker, token, "postgresql://", "db.invalid"):
        assert value not in caplog.text and value not in result.text


def test_independent_sessions_survive_application_restart(client, passwords):
    first_csrf = sign_in(client, passwords)
    with TestClient(create_app(), base_url=ORIGIN) as other:
        other_csrf = sign_in(other, passwords)
        assert other.post(LOGOUT, headers=write_headers(first_csrf)).status_code == 403
        assert client.post(LOGOUT, headers=write_headers(other_csrf)).status_code == 403
        assert other.post(LOGOUT, headers=write_headers(other_csrf)).status_code == 204
    with TestClient(create_app(), base_url=ORIGIN) as restarted:
        restarted.cookies.set(COOKIE, client.cookies[COOKIE])
        assert restarted.get(ME).json()["csrf_token"] == first_csrf
        assert restarted.post(LOGOUT, headers=write_headers(first_csrf)).status_code == 204
    assert client.get(ME).status_code == 401


def test_login_rotation_logout_and_session_storage(client, postgres, passwords, caplog):
    assert client.get(ME).status_code == 401
    first_csrf = sign_in(client, passwords, "  DEMO.Requester ")
    first = client.cookies[COOKIE]
    result = client.get(ME)
    assert result.headers["cache-control"] == "no-store"
    assert result.json() == {
        "user_id": str(REQUESTER),
        "display_name": "Demo Requester",
        "roles": ["requester"],
        "csrf_token": first_csrf,
    }
    assert first not in result.text
    with postgres.connect() as db:
        row = db.execute(
            """SELECT token_digest, expires_at - now() BETWEEN interval '7 hours 59 minutes'
               AND interval '8 hours' FROM sessions WHERE token_digest = %s""",
            (digest(first),),
        ).fetchone()
        assert row == (digest(first), True)
        assert db.execute(
            "SELECT count(*) FROM sessions WHERE token_digest = %s", (first,)
        ).fetchone() == (0,)

    second_csrf = sign_in(client, passwords)
    second = client.cookies[COOKIE]
    assert first != second and first_csrf != second_csrf
    assert client.get(ME, headers={"cookie": f"{COOKIE}={first}"}).status_code == 401
    assert client.post(LOGOUT, headers=write_headers(first_csrf)).status_code == 403
    assert client.get(ME).status_code == 200
    logged_out = client.post(LOGOUT, headers=write_headers(second_csrf))
    assert logged_out.status_code == 204 and not logged_out.content
    assert "Max-Age=0" in logged_out.headers["set-cookie"]
    assert COOKIE not in client.cookies
    assert client.get(ME, headers={"cookie": f"{COOKIE}={second}"}).status_code == 401
    assert "authentication" in caplog.text
    for value in (
        first,
        second,
        first_csrf,
        second_csrf,
        passwords["demo.requester"],
        "demo.requester",
    ):
        assert value not in caplog.text


def test_invalid_credentials_and_safe_validation(client, passwords, caplog):
    wrong = secrets.token_urlsafe(24)
    for login in ("unknown", "demo.requester"):
        result = client.post(
            LOGIN, json={"login": login, "password": wrong}, headers={"Origin": ORIGIN}
        )
        assert result.status_code == 401 and result.json() == {"detail": "Invalid credentials"}
    for body in (
        {"login": " ", "password": wrong},
        {"login": "user\0", "password": wrong},
        {"login": "demo.requester", "password": wrong * 10},
        {"login": "demo.requester", "password": wrong, "roles": ["support"]},
        {"login": "demo.requester", "password": {"secret": wrong}},
    ):
        result = client.post(LOGIN, json=body, headers={"Origin": ORIGIN})
        assert result.status_code == 422
        assert wrong not in result.text
    assert wrong not in caplog.text
    assert COOKIE not in client.cookies


def test_account_and_role_revalidation(client, postgres, passwords):
    sign_in(client, passwords)
    try:
        with postgres.connect() as db:
            db.execute("INSERT INTO user_roles VALUES (%s, 'support')", (REQUESTER,))
        assert client.get(ME).json()["roles"] == ["requester", "support"]
        with postgres.connect() as db:
            db.execute("DELETE FROM user_roles WHERE user_id = %s", (REQUESTER,))
        assert client.get(ME).json()["roles"] == []
        with postgres.connect() as db:
            db.execute("UPDATE users SET active = false WHERE id = %s", (REQUESTER,))
        assert client.get(ME).status_code == 401
        result = client.post(
            LOGIN,
            headers={"Origin": ORIGIN},
            json={"login": "demo.requester", "password": passwords["demo.requester"]},
        )
        assert result.status_code == 401 and result.json() == {"detail": "Invalid credentials"}
    finally:
        with postgres.connect() as db:
            db.execute("UPDATE users SET active = true WHERE id = %s", (REQUESTER,))
            db.execute("DELETE FROM user_roles WHERE user_id = %s", (REQUESTER,))
            db.execute("INSERT INTO user_roles VALUES (%s, 'requester')", (REQUESTER,))
    assert client.get(ME).status_code == 401


def test_expiration_and_revocation(client, postgres, passwords):
    for query in (
        "UPDATE sessions SET expires_at = now() WHERE token_digest = %s",
        "DELETE FROM sessions WHERE token_digest = %s",
    ):
        sign_in(client, passwords)
        with postgres.connect() as db:
            db.execute(query, (digest(client.cookies[COOKIE]),))
        assert client.get(ME).status_code == 401


def test_exact_origin_and_csrf(client, passwords):
    body = {"login": "demo.support", "password": passwords["demo.support"]}
    bad_origins = [
        {},
        {"Origin": "null"},
        {"Origin": ORIGIN + "/"},
        {"Origin": "http://127.0.0.1"},
        {"Origin": "https://127.0.0.1:3000"},
        {"Origin": "http://localhost:3000"},
        [("Origin", ORIGIN), ("Origin", ORIGIN)],
    ]
    for headers in bad_origins:
        assert client.post(LOGIN, headers=headers, json=body).status_code == 403
    assert COOKIE not in client.cookies
    csrf = sign_in(client, passwords)
    for headers in bad_origins:
        assert (
            client.post(
                LOGOUT,
                headers=[
                    *list(headers.items() if isinstance(headers, dict) else headers),
                    ("X-CSRF-Token", csrf),
                ],
            ).status_code
            == 403
        )
    for headers in (
        {"Origin": ORIGIN},
        write_headers("invalid"),
        [("Origin", ORIGIN), ("X-CSRF-Token", csrf), ("X-CSRF-Token", csrf)],
    ):
        assert client.post(LOGOUT, headers=headers).status_code == 403
    result = client.get(ME, headers={"Origin": "https://other.example"})
    assert result.status_code == 403
    assert "access-control-allow-credentials" not in result.headers
    assert client.get(ME).status_code == 200


def test_cookie_security_by_origin(client, passwords, monkeypatch):
    for origin, cookie_name, secure in [
        (ORIGIN, COOKIE, False),
        ("https://desk.example", "__Host-desk_session", True),
    ]:
        monkeypatch.setenv("BROWSER_ORIGIN", origin)
        with TestClient(create_app(), base_url=origin) as browser:
            result = browser.post(
                LOGIN,
                headers={"Origin": origin, "X-Forwarded-Proto": "http"},
                json={"login": "demo.manager", "password": passwords["demo.manager"]},
            )
            assert result.status_code == 200
            cookie = result.headers["set-cookie"]
            assert cookie.startswith(cookie_name + "=")
            assert ("Secure" in cookie) == secure
            assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Max-Age=28800" in cookie
            assert "Path=/" in cookie and "Domain=" not in cookie
            assert browser.get(ME).status_code == 200
            logout = browser.post(
                LOGOUT, headers={"Origin": origin, "X-CSRF-Token": result.json()["csrf_token"]}
            )
            assert logout.status_code == 204
            cleared = logout.headers["set-cookie"]
            assert cleared.startswith(cookie_name + "=")
            assert ("Secure" in cleared) == secure
            assert "HttpOnly" in cleared and "SameSite=lax" in cleared and "Max-Age=0" in cleared
            assert "Path=/" in cleared and "Domain=" not in cleared
            assert cookie_name not in browser.cookies


def test_malformed_csrf_and_forbidden_logging(client, passwords, caplog):
    csrf = sign_in(client, passwords)
    for value in (b"", b"a" * 42, b"a" * 42 + b"\xff", b"!" * 43, b"b" * 4096):
        result = client.post(
            LOGOUT, headers=[(b"origin", ORIGIN.encode()), (b"x-csrf-token", value)]
        )
        assert result.status_code == 403 and last_log(caplog)["reason"] == "csrf"
    assert client.get("/probe/forbidden").status_code == 403
    assert last_log(caplog)["reason"] == "forbidden"
    assert client.post(LOGOUT, headers={"Origin": "null"}).status_code == 403
    assert last_log(caplog)["reason"] == "origin"
    assert client.post(LOGOUT, headers=write_headers(csrf)).status_code == 204
    assert csrf not in caplog.text


def test_throttle_normalizes_login_and_ignores_forwarded_headers(client, passwords):
    for i in range(6):
        result = client.post(
            LOGIN,
            headers={"Origin": ORIGIN, "X-Forwarded-For": f"192.0.2.{i}"},
            json={
                "login": " demo.REQUESTER " if i % 2 else "demo.requester",
                "password": secrets.token_urlsafe(24),
            },
        )
        assert result.status_code == (401 if i < 5 else 429)
    assert 0 < int(result.headers["retry-after"]) <= 60
    sign_in(client, passwords, "demo.manager")


def test_demo_password_rotation(postgres, client, passwords):
    sign_in(client, passwords)
    new = secrets.token_urlsafe(24)
    with pytest.raises(ValueError):
        set_password(postgres, "demo.requester", "")
    try:
        set_password(postgres, "demo.requester", new)
        assert client.get(ME).status_code == 401
        assert (
            client.post(
                LOGIN,
                headers={"Origin": ORIGIN},
                json={"login": "demo.requester", "password": passwords["demo.requester"]},
            ).status_code
            == 401
        )
        sign_in(client, {"demo.requester": new})
    finally:
        set_password(postgres, "demo.requester", passwords["demo.requester"])


def test_demo_password_boundaries(client, postgres, passwords, monkeypatch, capsys):
    name = "demo.requester"
    sign_in(client, passwords, name)
    for invalid in (secrets.token_hex(7), secrets.token_hex(129)[:257], " " * 15):
        monkeypatch.setattr("sys.stdin", StringIO(invalid + "\n"))
        with pytest.raises(ValueError):
            set_password(postgres, name, read_password())
        assert client.get(ME).status_code == 200
    try:
        for size in (15, 256):
            value = secrets.token_hex(128)[:size]
            monkeypatch.setattr("sys.stdin", StringIO(value + "\r\n"))
            set_password(postgres, name, read_password())
            assert client.get(ME).status_code == 401
            sign_in(client, {name: value})
            captured = capsys.readouterr()
            assert value not in captured.out + captured.err
    finally:
        set_password(postgres, name, passwords[name])


def synthetic_ticket(db, *, category="equipment", support=None, approver=None, app_id=None):
    ticket = db.execute(
        """INSERT INTO tickets (requester_id, category, status, support_id, current_rev, version)
           VALUES (%s, %s, %s, %s, 1, 1) RETURNING id""",
        (REQUESTER, category, "Pending approval" if approver else "In progress", support),
    ).fetchone()[0]
    db.execute(
        """INSERT INTO revisions (ticket_id, rev, author_id, category, item_id, quantity,
               app_id, level, justification, priority, policy_version, response_due_at, disposition_due_at)
           VALUES (%s, 1, %s, %s, %s, %s, %s, %s, 'Fixture', 'P4', 'v1', now(), now())""",
        (
            ticket,
            REQUESTER,
            category,
            None if app_id else HEADSET,
            None if app_id else 1,
            app_id,
            "edit" if app_id else None,
        ),
    )
    if approver:
        approval = db.execute(
            """INSERT INTO approvals (ticket_id, rev, approver_id, decision)
               VALUES (%s, 1, %s, 'pending') RETURNING id""",
            (ticket, approver),
        ).fetchone()[0]
        return str(ticket), str(approval)
    return str(ticket), None


def test_queue_scopes_and_action_guards(client, postgres, passwords):
    with postgres.connect() as db:
        conversation = db.execute(
            "INSERT INTO conversations (requester_id) VALUES (%s) RETURNING id", (REQUESTER,)
        ).fetchone()[0]
        app_id = db.execute(
            "INSERT INTO applications (name, active, owner_id) VALUES ('Reporting', true, %s) RETURNING id",
            (SUPPORT,),
        ).fetchone()[0]
        work, _ = synthetic_ticket(db, support=SUPPORT)
        equipment, manager_approval = synthetic_ticket(db, approver=MANAGER)
        access, owner_approval = synthetic_ticket(
            db, category="access", approver=SUPPORT, app_id=app_id
        )
        _, self_approval = synthetic_ticket(
            db, category="access", approver=REQUESTER, app_id=app_id
        )
        _, wrong_approval = synthetic_ticket(db, approver=SUPPORT)

    def check(action, resource, csrf):
        return client.post(f"/probe/{action}/{resource}", headers=write_headers(csrf)).status_code

    assert client.get("/probe").status_code == 401
    try:
        csrf = sign_in(client, passwords, "demo.support")
        assert client.get("/probe").json() == {
            "assigned": [work],
            "own": [],
            "approvals": [],
            "conversations": [],
        }
        # Application ownership alone does not grant the Approver role.
        assert check("approval", owner_approval, csrf) == 404
        assert check("support", work, csrf) == 200
        assert check("support", work, "incorrect") == 403
        assert check("support", equipment, csrf) == 404
        with postgres.connect() as db:
            db.execute("INSERT INTO user_roles VALUES (%s, 'approver')", (SUPPORT,))
            db.execute("INSERT INTO user_roles VALUES (%s, 'support')", (MANAGER,))
            db.execute(
                "INSERT INTO user_roles VALUES (%s, 'support'), (%s, 'approver')",
                (REQUESTER, REQUESTER),
            )
        assert client.get("/probe").json()["approvals"] == [owner_approval]
        assert check("approval", owner_approval, csrf) == 200
        assert check("approval", wrong_approval, csrf) == 404
        assert check("approval", manager_approval, csrf) == 404
        with postgres.connect() as db:
            db.execute("UPDATE applications SET owner_id = %s WHERE id = %s", (REQUESTER, app_id))
        assert check("approval", owner_approval, csrf) == 404

        csrf = sign_in(client, passwords, "demo.requester")
        view = client.get("/probe").json()
        assert {work, equipment, access}.issubset(view["own"])
        assert view["conversations"] == [str(conversation)]
        assert view["assigned"] == view["approvals"] == []
        assert check("approval", self_approval, csrf) == 404
        assert check("support", work, csrf) == 404

        csrf = sign_in(client, passwords, "demo.manager")
        assert client.get("/probe").json() == {
            "own": [],
            "assigned": [],
            "approvals": [manager_approval],
            "conversations": [],
        }
        assert check("support", work, csrf) == 404
        assert check("approval", manager_approval, csrf) == 200
        assert check("approval", uuid4(), csrf) == 404
        with postgres.connect() as db:
            db.execute("UPDATE tickets SET version = 2 WHERE id = %s", (equipment,))
        assert check("approval", manager_approval, csrf) == 409
        with postgres.connect() as db:
            db.execute("UPDATE users SET manager_id = %s WHERE id = %s", (SUPPORT, REQUESTER))
        assert check("approval", manager_approval, csrf) == 404
        assert client.get("/probe").json()["approvals"] == []
        with postgres.connect() as db:
            db.execute("UPDATE users SET manager_id = %s WHERE id = %s", (MANAGER, REQUESTER))
            db.execute(
                "UPDATE approvals SET invalidated_at = now() WHERE id = %s", (manager_approval,)
            )
        assert check("approval", manager_approval, csrf) == 409
        assert client.get("/probe").json()["approvals"] == []
    finally:
        with postgres.connect() as db:
            db.execute("UPDATE users SET manager_id = %s WHERE id = %s", (MANAGER, REQUESTER))
            db.execute(
                """DELETE FROM user_roles WHERE (user_id = %s AND role <> 'requester')
                       OR (user_id = %s AND role <> 'support') OR (user_id = %s AND role <> 'approver')""",
                (REQUESTER, SUPPORT, MANAGER),
            )


@pytest.fixture
def pending(request, postgres):
    category = getattr(request, "param", "equipment")
    app_id = uuid4() if category == "access" else None
    with postgres.connect() as db:
        if app_id:
            db.execute(
                "INSERT INTO applications (id, name, active, owner_id) VALUES (%s, %s, true, %s)",
                (app_id, str(app_id), MANAGER),
            )
        ticket, approval = synthetic_ticket(db, category=category, approver=MANAGER, app_id=app_id)
    try:
        yield UUID(ticket), UUID(approval), app_id
    finally:
        with postgres.connect() as db:
            db.execute(
                "UPDATE approvals SET invalidated_at = now() WHERE id = %s AND invalidated_at IS NULL",
                (approval,),
            )


@pytest.mark.parametrize("change", ["stale", "approved", "rejected", "invalidated", "ticket_state"])
def test_decision_conflict_hidden_from_queue(client, passwords, postgres, pending, change):
    ticket, approval, _ = pending
    csrf = sign_in(client, passwords, "demo.manager")
    path = f"/probe/approval/{approval}"
    assert str(approval) in client.get("/probe").json()["approvals"]
    for params in ({"revision": 2}, {"version": 2}):
        assert client.post(path, params=params, headers=write_headers(csrf)).status_code == 409

    with postgres.connect() as db:
        if change == "stale":
            db.execute(
                """
                INSERT INTO revisions (ticket_id, rev, author_id, category, item_id, quantity,
                    justification, priority, policy_version, response_due_at, disposition_due_at)
                VALUES (%s, 2, %s, 'equipment', %s, 2, 'Fixture', 'P4', 'v1', now(), now())
            """,
                (ticket, REQUESTER, HEADSET),
            )
            db.execute("UPDATE tickets SET current_rev = 2 WHERE id = %s", (ticket,))
        elif change == "ticket_state":
            db.execute("UPDATE tickets SET status = 'Needs attention' WHERE id = %s", (ticket,))
        elif change == "invalidated":
            db.execute("UPDATE approvals SET invalidated_at = now() WHERE id = %s", (approval,))
        else:
            db.execute(
                "UPDATE approvals SET decision = %s, decided_at = now(), reason = 'Fixture' WHERE id = %s",
                (change, approval),
            )
    assert str(approval) not in client.get("/probe").json()["approvals"]
    assert client.post(path, headers=write_headers(csrf)).status_code == 409
    if change == "stale":
        assert (
            client.post(path, params={"revision": 2}, headers=write_headers(csrf)).status_code
            == 409
        )
    # An unrelated actor cannot use conflicts to distinguish a known ID.
    other = sign_in(client, passwords, "demo.support")
    assert client.post(path, headers=write_headers(other)).status_code == 404


@pytest.mark.parametrize("pending", ["access"], indirect=True)
def test_access_authority_precedes_conflicts(client, passwords, postgres, pending):
    ticket, approval, app_id = pending
    path = f"/probe/approval/{approval}"
    csrf = sign_in(client, passwords, "demo.manager")
    assert client.post(path, headers=write_headers(csrf)).status_code == 200
    with postgres.connect() as db:
        db.execute("UPDATE applications SET active = false WHERE id = %s", (app_id,))
    assert str(approval) not in client.get("/probe").json()["approvals"]
    assert client.post(path, headers=write_headers(csrf)).status_code == 404
    with postgres.connect() as db:
        db.execute(
            "UPDATE applications SET active = true, owner_id = %s WHERE id = %s", (SUPPORT, app_id)
        )
        db.execute("UPDATE tickets SET version = 2 WHERE id = %s", (ticket,))
    assert client.post(path, headers=write_headers(csrf)).status_code == 404


@pytest.mark.parametrize("pending", ["equipment", "access"], indirect=True)
def test_decision_locks_last_until_caller_ends_transaction(client, postgres, pending):
    ticket, approval, app_id = pending
    actor = Actor(MANAGER, "Fixture", frozenset({Role.APPROVER}))
    locked = [
        ("tickets", "id", ticket),
        ("approvals", "id", approval),
        ("users", "id", MANAGER),
        ("user_roles", "user_id", MANAGER),
        ("applications", "id", app_id) if app_id else ("users", "id", REQUESTER),
    ]
    with postgres.connect(autocommit=True) as competitor:
        with Session(client.app.state.database.engine) as db, db.begin():
            require_decision(db, actor, approval, 1, 1)
            for table, key, value in locked:
                with pytest.raises(psycopg.errors.LockNotAvailable):
                    competitor.execute(
                        f"SELECT * FROM {table} WHERE {key} = %s FOR UPDATE NOWAIT", (value,)
                    )
        for table, key, value in locked:
            assert competitor.execute(
                f"SELECT 1 FROM {table} WHERE {key} = %s FOR UPDATE NOWAIT", (value,)
            ).fetchone()


def test_decision_refreshes_cached_state_and_role(client, postgres, pending):
    _, approval, _ = pending
    actor = Actor(MANAGER, "Fixture", frozenset({Role.APPROVER}))
    with Session(client.app.state.database.engine) as db, db.begin():
        cached = db.get(Approval, approval)
        assert cached.decision == "pending"
        with postgres.connect() as owner:
            owner.execute(
                "UPDATE approvals SET decision = 'approved', decided_at = now() WHERE id = %s",
                (approval,),
            )
        with pytest.raises(Conflict):
            require_decision(db, actor, approval, 1, 1)
        assert cached.decision == "approved"

    try:
        with postgres.connect() as owner:
            owner.execute(
                "DELETE FROM user_roles WHERE user_id = %s AND role = 'approver'", (MANAGER,)
            )
        with (
            Session(client.app.state.database.engine) as db,
            db.begin(),
            pytest.raises(Inaccessible),
        ):
            require_decision(db, actor, approval, 1, 1)
    finally:
        with postgres.connect() as owner:
            owner.execute(
                "INSERT INTO user_roles VALUES (%s, 'approver') ON CONFLICT DO NOTHING", (MANAGER,)
            )
