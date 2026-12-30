from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.db.models import Ticket
from app.services import credentials
from app.services.authorization import (
    Actor,
    Conflict,
    Inaccessible,
    Role,
    require_revision,
    require_support_action,
)
from app.services.credentials import LoginThrottle, Throttled


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "null",
        "*",
        "http://desk.example",
        "http://localhost.example",
        "https://desk.example/",
        "https://desk.example/path",
        "https://desk.example?x",
        "https://desk.example#x",
        "https://user@desk.example",
        "https://desk.example:0",
        "https://one.example https://two.example",
    ],
)
def test_invalid_browser_origins(origin):
    with pytest.raises(ValidationError):
        Settings(database_url="postgresql://desk_runtime:fixture@db/desk", browser_origin=origin)


def test_deployment_rejects_insecure_origin():
    with pytest.raises(ValidationError):
        Settings(
            database_url="postgresql://desk_runtime:fixture@db.example/desk?"
            "sslmode=verify-full&sslrootcert=/etc/ssl/certs/aws-rds.pem&gssencmode=disable",
            rds_endpoint="db.example",
            browser_origin="http://localhost:3000",
        )


def test_login_throttle_memory_bound_and_expiration(monkeypatch):
    now = 100
    monkeypatch.setattr(credentials, "monotonic", lambda: now)
    throttle = LoginThrottle()
    for i in range(throttle.TOTAL):
        with throttle.admit(str(i)):
            pass
    with pytest.raises(Throttled) as exc, throttle.admit("another"):
        pytest.fail("Global limit exceeded")
    assert exc.value.retry_after == throttle.WINDOW
    now += throttle.WINDOW
    with throttle.admit("another"):
        pass


def test_password_verification_slots_are_bounded_and_released():
    throttle = LoginThrottle()
    with (
        throttle.admit("first"),
        throttle.admit("second"),
        pytest.raises(Throttled),
        throttle.admit("third"),
    ):
        pytest.fail("Concurrent limit exceeded")
    with pytest.raises(ValueError), throttle.admit("first"):
        raise ValueError
    with throttle.admit("first"), throttle.admit("second"):
        pass


def test_roles_exclude_business_relationships():
    assert set(Role) == {"requester", "support", "approver"}


def test_revision_requires_owner_and_current_state():
    requester = uuid4()
    actor = Actor(requester, "Fixture", frozenset(Role))
    ticket = Ticket(
        requester_id=requester, current_rev=2, version=4, status="Approved", category="equipment"
    )
    require_revision(actor, ticket, 2, 4)
    for other in [
        Actor(uuid4(), "Other", actor.roles),
        Actor(requester, "Fixture", frozenset({Role.SUPPORT})),
    ]:
        with pytest.raises(Inaccessible):
            require_revision(other, ticket, 2, 4)
    for rev, version in [(1, 4), (2, 3)]:
        with pytest.raises(Conflict):
            require_revision(actor, ticket, rev, version)
    ticket.status = "Needs attention"
    ticket.fulfillment_started_at = datetime.now(UTC)
    with pytest.raises(Conflict):
        require_revision(actor, ticket, 2, 4)


def test_support_requires_role_assignment_and_separation():
    actor = Actor(uuid4(), "Fixture", frozenset(Role))
    ticket = Ticket(
        requester_id=uuid4(),
        support_id=actor.user_id,
        current_rev=1,
        version=2,
        status="In progress",
        category="equipment",
    )
    require_support_action(actor, ticket, "complete", 1, 2)
    for other in [
        Actor(uuid4(), "Other", actor.roles),
        Actor(actor.user_id, "Fixture", frozenset({Role.REQUESTER})),
    ]:
        with pytest.raises(Inaccessible):
            require_support_action(other, ticket, "complete", 1, 2)
    for action, rev, version in [("complete", 1, 1), ("complete", 2, 2), ("resolve", 1, 2)]:
        with pytest.raises(Conflict):
            require_support_action(actor, ticket, action, rev, version)
    ticket.status = "Fulfilled"
    with pytest.raises(Conflict):
        require_support_action(actor, ticket, "complete", 1, 2)
    ticket.status = "In progress"
    ticket.requester_id = actor.user_id
    with pytest.raises(Inaccessible):
        require_support_action(actor, ticket, "complete", 1, 2)


@pytest.mark.parametrize(
    ("category", "status", "allowed"),
    [
        ("software", "Open", {"start"}),
        ("software", "In progress", {"record_work", "resolve"}),
        ("equipment", "Pending approval", set()),
        ("equipment", "Approved", {"start"}),
        ("equipment", "In progress", {"complete"}),
        ("access", "Approved", set()),
        ("access", "In progress", set()),
        ("equipment", "Needs attention", {"record_work", "reconcile", "retry", "close_failed"}),
        ("access", "Needs attention", {"record_work", "reconcile", "retry", "close_failed"}),
        ("software", "Resolved", set()),
        ("equipment", "Rejected", set()),
        ("access", "Failed", set()),
    ],
)
def test_support_action_boundaries(category, status, allowed):
    actor = Actor(uuid4(), "Fixture", frozenset({Role.SUPPORT}))
    ticket = Ticket(
        requester_id=uuid4(),
        support_id=actor.user_id,
        current_rev=2,
        version=3,
        status=status,
        category=category,
    )
    for action in (
        "start",
        "record_work",
        "resolve",
        "complete",
        "reconcile",
        "retry",
        "close_failed",
        "unknown",
    ):
        if action in allowed:
            require_support_action(actor, ticket, action, 2, 3)
        else:
            with pytest.raises(Conflict):
                require_support_action(actor, ticket, action, 2, 3)
    ticket.support_id = None
    with pytest.raises(Inaccessible):
        require_support_action(actor, ticket, "start", 2, 3)


@pytest.mark.parametrize(
    ("category", "status", "allowed"),
    [
        ("software", "Open", False),
        ("software", "Needs attention", False),
        ("equipment", "Pending approval", True),
        ("access", "Approved", True),
        ("access", "Needs attention", True),
        ("equipment", "In progress", False),
        ("equipment", "Fulfilled", False),
        ("access", "Rejected", False),
        ("access", "Failed", False),
    ],
)
def test_revision_category_and_state_boundaries(category, status, allowed):
    actor = Actor(uuid4(), "Fixture", frozenset({Role.REQUESTER}))
    ticket = Ticket(
        requester_id=actor.user_id, current_rev=1, version=2, category=category, status=status
    )
    if allowed:
        require_revision(actor, ticket, 1, 2)
        ticket.fulfillment_started_at = datetime.now(UTC)
    with pytest.raises(Conflict):
        require_revision(actor, ticket, 1, 2)
