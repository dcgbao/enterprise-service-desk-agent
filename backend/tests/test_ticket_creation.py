"""PostgreSQL and FastAPI integration tests for T06 draft persistence and confirmation."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import secrets
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from postgres_fixture import disposable_postgres
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.tickets import ConfirmTicketResponse
from app.db.demo_password import ACCOUNTS, set_password
from app.db.initialize import initialize
from app.db.models import (
    Approval,
    CommandReceipt,
    IntakeDraft,
    Revision,
    Ticket,
    TicketEvent,
)
from app.db.seed import HEADSET, MANAGER, REQUESTER, SUPPORT, seed
from app.main import create_app
from app.services import intake as intake_service
from app.services.authorization import Actor, Conflict, Inaccessible, Role, assigned_approvals
from app.services.intake import (
    DraftPhase,
    InvalidInput,
    confirm_and_create,
    get_latest_draft,
    save_draft,
)

ORIGIN = "http://127.0.0.1:3000"
LOGIN = "/api/auth/login"
TICKETS = "/api/tickets"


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


@pytest.fixture
def client(postgres, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", str(postgres.runtime().database_url))
    monkeypatch.setenv("BROWSER_ORIGIN", ORIGIN)
    app = create_app()
    with TestClient(app, base_url=ORIGIN) as browser:
        yield browser


def sign_in(client, passwords, login="demo.requester"):
    response = client.post(
        LOGIN,
        headers={"Origin": ORIGIN},
        json={"login": login, "password": passwords[login]},
    )
    assert response.status_code == 200
    return response.json()["csrf_token"]


def write_headers(csrf: str, idempotency_key: str | None = None) -> dict[str, str]:
    headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def requester_actor(user_id: UUID = REQUESTER, roles=frozenset({Role.REQUESTER})) -> Actor:
    return Actor(user_id=user_id, display_name="Demo Requester", roles=roles)


def create_conversation_and_turn(postgres, owner_id: UUID = REQUESTER) -> tuple[UUID, UUID]:
    conversation_id = uuid4()
    turn_id = uuid4()
    with postgres.connect() as db:
        db.execute(
            "INSERT INTO conversations (id, requester_id) VALUES (%s, %s)",
            (conversation_id, owner_id),
        )
        db.execute(
            "INSERT INTO intake_turns (conversation_id, turn_id, deadline_at) VALUES (%s, %s, now() + interval '45 seconds')",
            (conversation_id, turn_id),
        )
    return conversation_id, turn_id


def equipment_fields(**overrides):
    base = {
        "category": "equipment",
        "item_id": str(HEADSET),
        "quantity": 2,
        "justification": "Needed for client support calls",
        "reported_impact": "team",
        "reported_urgency": "blocked",
        "priority_evidence": "Support team cannot join customer calls",
    }
    base.update(overrides)
    return base


def test_draft_persistence_versioning_and_guards(client, postgres):
    engine = client.app.state.database.engine
    actor = requester_actor()
    other = Actor(SUPPORT, "Demo Support", frozenset({Role.REQUESTER, Role.SUPPORT}))
    non_requester = Actor(MANAGER, "Demo Manager", frozenset({Role.APPROVER}))
    conversation_id, turn_id = create_conversation_and_turn(postgres)

    assert get_latest_draft(engine, actor, conversation_id) is None

    with pytest.raises(Inaccessible):
        save_draft(
            engine,
            other,
            conversation_id=conversation_id,
            turn_id=turn_id,
            expected_version=None,
            phase=DraftPhase.COLLECTING,
            validated_fields={"category": "equipment"},
        )
    with pytest.raises(Inaccessible):
        save_draft(
            engine,
            non_requester,
            conversation_id=conversation_id,
            turn_id=turn_id,
            expected_version=None,
            phase=DraftPhase.COLLECTING,
            validated_fields={"category": "equipment"},
        )
    with pytest.raises(InvalidInput):
        save_draft(
            engine,
            actor,
            conversation_id=conversation_id,
            turn_id=turn_id,
            expected_version=None,
            phase=DraftPhase.SUBMITTED,
            validated_fields={"category": "equipment"},
        )
    # Ready phases require empty missing_fields and a compatible category.
    for bad_phase, bad_fields, bad_missing in (
        (DraftPhase.READY_TO_SUBMIT, equipment_fields(), ["justification"]),
        (
            DraftPhase.READY_TO_ESCALATE,
            {"category": "software", "product": "VPN", "symptoms": "Disconnects"},
            ["product"],
        ),
        (
            DraftPhase.READY_TO_SUBMIT,
            {"category": "software", "product": "VPN", "symptoms": "Disconnects"},
            [],
        ),
        (DraftPhase.READY_TO_ESCALATE, equipment_fields(), []),
        (DraftPhase.READY_TO_ESCALATE, {"category": "access", "level": "read_only"}, []),
        (DraftPhase.READY_TO_SUBMIT, {"quantity": 1}, []),
    ):
        with pytest.raises(InvalidInput):
            save_draft(
                engine,
                actor,
                conversation_id=conversation_id,
                turn_id=turn_id,
                expected_version=None,
                phase=bad_phase,
                validated_fields=bad_fields,
                missing_fields=bad_missing,
            )
    with pytest.raises(Conflict):
        save_draft(
            engine,
            actor,
            conversation_id=conversation_id,
            turn_id=turn_id,
            expected_version=1,
            phase=DraftPhase.COLLECTING,
            validated_fields={"category": "equipment"},
        )

    v1 = save_draft(
        engine,
        actor,
        conversation_id=conversation_id,
        turn_id=turn_id,
        expected_version=None,
        phase=DraftPhase.COLLECTING,
        validated_fields={"category": "equipment", "item_id": HEADSET},
        missing_fields=["quantity", "justification"],
    )
    assert v1.version == 1
    assert v1.phase == DraftPhase.COLLECTING
    assert v1.validated_fields["item_id"] == str(HEADSET)
    assert v1.missing_fields == ("quantity", "justification")

    with pytest.raises(Conflict):
        save_draft(
            engine,
            actor,
            conversation_id=conversation_id,
            turn_id=turn_id,
            expected_version=0,
            phase=DraftPhase.READY_TO_SUBMIT,
            validated_fields=equipment_fields(),
        )

    v2 = save_draft(
        engine,
        actor,
        conversation_id=conversation_id,
        turn_id=turn_id,
        expected_version=1,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields=equipment_fields(),
        missing_fields=[],
    )
    assert v2.version == 2
    assert v2.phase == DraftPhase.READY_TO_SUBMIT
    assert get_latest_draft(engine, actor, conversation_id) == v2

    v3 = save_draft(
        engine,
        actor,
        conversation_id=conversation_id,
        turn_id=turn_id,
        expected_version=2,
        phase=DraftPhase.CLOSED,
        validated_fields=equipment_fields(),
    )
    assert v3.version == 3
    assert v3.phase == DraftPhase.CLOSED

    with pytest.raises(Conflict):
        save_draft(
            engine,
            actor,
            conversation_id=conversation_id,
            turn_id=turn_id,
            expected_version=3,
            phase=DraftPhase.COLLECTING,
            validated_fields=equipment_fields(),
        )


def test_equipment_confirmation_creates_ticket_revision_approval_events_and_receipt(
    client, postgres, passwords
):
    engine = client.app.state.database.engine
    actor = requester_actor()
    conversation_id, turn_id = create_conversation_and_turn(postgres)
    # Include untrusted draft fields that the backend must ignore.
    fields = equipment_fields(
        priority="P1",
        approver_id=str(SUPPORT),
        support_id=str(SUPPORT),
        status="Approved",
    )
    save_draft(
        engine,
        actor,
        conversation_id=conversation_id,
        turn_id=turn_id,
        expected_version=None,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields=fields,
    )

    csrf = sign_in(client, passwords, "demo.requester")
    key = f"equip-{uuid4()}"
    response = client.post(
        TICKETS,
        headers=write_headers(csrf, key),
        json={"conversation_id": str(conversation_id), "draft_version": 1, "confirmed": True},
    )
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert ConfirmTicketResponse.model_validate(body).model_dump(mode="json") == body
    assert body["conversation_id"] == str(conversation_id)
    assert body["draft_version"] == 1
    assert body["revision"] == 1
    assert body["ticket_version"] == 1
    assert body["result_code"] == "created"
    ticket_id = UUID(body["ticket_id"])
    approval_id = UUID(body["approval_id"])

    with Session(engine) as db:
        ticket = db.get(Ticket, ticket_id)
        assert ticket is not None
        assert ticket.requester_id == REQUESTER
        assert ticket.conversation_id == conversation_id
        assert ticket.draft_version == 1
        assert ticket.category == "equipment"
        assert ticket.status == "Pending approval"
        assert ticket.current_rev == 1
        assert ticket.version == 1
        assert ticket.support_id is None

        revision = db.get(Revision, (ticket_id, 1))
        assert revision is not None
        assert revision.category == "equipment"
        assert revision.author_id == REQUESTER
        assert revision.item_id == HEADSET
        assert revision.quantity == 2
        assert revision.justification == "Needed for client support calls"
        assert revision.reported_impact == "team"
        assert revision.reported_urgency == "blocked"
        assert revision.priority_evidence == "Support team cannot join customer calls"
        assert revision.policy_version == "v1"
        assert revision.priority == "P2"
        assert revision.response_due_at == ticket.created_at + timedelta(hours=4)
        assert revision.disposition_due_at == ticket.created_at + timedelta(hours=24)

        approval = db.get(Approval, approval_id)
        assert approval is not None
        assert approval.ticket_id == ticket_id
        assert approval.rev == 1
        assert approval.approver_id == MANAGER
        assert approval.decision == "pending"
        assert approval.invalidated_at is None

        manager_actor = Actor(MANAGER, "Demo Manager", frozenset({Role.APPROVER}))
        assert approval_id in [row.id for row in db.scalars(assigned_approvals(manager_actor))]

        submitted = db.get(IntakeDraft, (conversation_id, 2))
        assert submitted is not None
        assert submitted.phase == DraftPhase.SUBMITTED.value
        assert submitted.turn_id == turn_id

        events = list(
            db.scalars(
                select(TicketEvent)
                .where(TicketEvent.ticket_id == ticket_id)
                .order_by(TicketEvent.occurred_at.asc(), TicketEvent.id.asc())
            )
        )
        assert [event.action for event in events] == ["created", "approval_requested"]
        assert events[0].actor_id == REQUESTER
        assert events[0].to_status == "Pending approval"
        assert events[1].actor_id is None
        assert events[1].audit_details["approver_id"] == str(MANAGER)
        assert events[1].audit_details["routing_basis"] == "direct_manager"
        assert events[0].correlation_id == events[1].correlation_id

        receipt = db.get(CommandReceipt, (str(REQUESTER), "ticket.confirm_and_create", key))
        assert receipt is not None
        assert receipt.http_status == 201
        assert receipt.resource_id == ticket_id
        assert receipt.response_snapshot == body


def test_access_confirmation_and_existing_entitlement_handling(client, postgres, passwords):
    engine = client.app.state.database.engine
    actor = requester_actor()
    app_id = uuid4()
    with postgres.connect() as db:
        db.execute(
            "INSERT INTO applications (id, name, active, owner_id) VALUES (%s, %s, true, %s)",
            (app_id, f"Analytics-{app_id}", MANAGER),
        )
        db.execute(
            "INSERT INTO access_rules (app_id, level, department) VALUES (%s, 'read_only', 'Operations')",
            (app_id,),
        )

    csrf = sign_in(client, passwords, "demo.requester")

    # 1. Valid access request routes to Application Owner.
    conv1, turn1 = create_conversation_and_turn(postgres)
    save_draft(
        engine,
        actor,
        conversation_id=conv1,
        turn_id=turn1,
        expected_version=None,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields={
            "category": "access",
            "app_id": str(app_id),
            "level": "read_only",
            "justification": "Need weekly operational dashboards",
        },
    )
    res1 = client.post(
        TICKETS,
        headers=write_headers(csrf, f"access-ok-{uuid4()}"),
        json={"conversation_id": str(conv1), "draft_version": 1, "confirmed": True, "intent": "submit"},
    )
    assert res1.status_code == 201
    body1 = res1.json()
    ticket_id = UUID(body1["ticket_id"])
    approval_id = UUID(body1["approval_id"])
    with Session(engine) as db:
        ticket = db.get(Ticket, ticket_id)
        revision = db.get(Revision, (ticket_id, 1))
        approval = db.get(Approval, approval_id)
        assert ticket.category == "access"
        assert ticket.status == "Pending approval"
        assert revision.app_id == app_id
        assert revision.level == "read_only"
        assert revision.priority == "P4"
        assert approval.approver_id == MANAGER

    # 2. Disallowed access level for department is blocked with 422.
    conv_denied, turn_denied = create_conversation_and_turn(postgres)
    save_draft(
        engine,
        actor,
        conversation_id=conv_denied,
        turn_id=turn_denied,
        expected_version=None,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields={
            "category": "access",
            "app_id": str(app_id),
            "level": "edit",
            "justification": "Want edit access",
        },
    )
    denied = client.post(
        TICKETS,
        headers=write_headers(csrf, f"access-denied-{uuid4()}"),
        json={"conversation_id": str(conv_denied), "draft_version": 1, "confirmed": True},
    )
    assert denied.status_code == 422

    # 3. Existing entitlement skips ticket creation and returns 200 already_held + idempotent replay.
    with postgres.connect() as db:
        db.execute(
            """INSERT INTO access_grants (ticket_id, rev, requester_id, app_id, level)
               VALUES (%s, 1, %s, %s, 'read_only')""",
            (ticket_id, REQUESTER, app_id),
        )
    conv2, turn2 = create_conversation_and_turn(postgres)
    save_draft(
        engine,
        actor,
        conversation_id=conv2,
        turn_id=turn2,
        expected_version=None,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields={
            "category": "access",
            "app_id": str(app_id),
            "level": "read_only",
            "justification": "Duplicate access request",
        },
    )
    held_key = f"access-held-{uuid4()}"
    held = client.post(
        TICKETS,
        headers=write_headers(csrf, held_key),
        json={"conversation_id": str(conv2), "draft_version": 1, "confirmed": True},
    )
    assert held.status_code == 200
    assert ConfirmTicketResponse.model_validate(held.json()).model_dump(mode="json") == held.json()
    assert held.json() == {
        "ticket_id": None,
        "approval_id": None,
        "conversation_id": str(conv2),
        "draft_version": 1,
        "revision": None,
        "ticket_version": None,
        "result_code": "already_held",
    }
    replay = client.post(
        TICKETS,
        headers=write_headers(csrf, held_key),
        json={"conversation_id": str(conv2), "draft_version": 1, "confirmed": True},
    )
    assert replay.status_code == 200
    assert replay.json() == held.json()
    assert ConfirmTicketResponse.model_validate(replay.json()).model_dump(mode="json") == replay.json()

    with Session(engine) as db:
        assert db.scalar(select(Ticket.id).where(Ticket.conversation_id == conv2)) is None
        closed = db.get(IntakeDraft, (conv2, 2))
        assert closed is not None and closed.phase == DraftPhase.CLOSED.value


def test_software_escalation_assigns_support_without_self_assignment(client, postgres, passwords):
    engine = client.app.state.database.engine
    actor = requester_actor()
    conv_id, turn_id = create_conversation_and_turn(postgres)
    save_draft(
        engine,
        actor,
        conversation_id=conv_id,
        turn_id=turn_id,
        expected_version=None,
        phase=DraftPhase.READY_TO_ESCALATE,
        validated_fields={
            "category": "software",
            "product": "SyncClient",
            "symptoms": "Fails to authenticate after restart",
            "environment": "macOS 15",
            "attempted_steps": ["Cleared local token cache"],
            "reported_impact": "organization",
            "reported_urgency": "blocked",
            "priority_evidence": "All employees unable to sync files",
        },
        evidence_refs=["kb:sync-reset:v1#0"],
    )

    # Even if requester temporarily holds the support role, they must not be assigned their own ticket.
    try:
        with postgres.connect() as db:
            db.execute(
                "INSERT INTO user_roles VALUES (%s, 'support') ON CONFLICT DO NOTHING",
                (REQUESTER,),
            )
        csrf = sign_in(client, passwords, "demo.requester")
        res = client.post(
            TICKETS,
            headers=write_headers(csrf, f"sw-{uuid4()}"),
            json={
                "conversation_id": str(conv_id),
                "draft_version": 1,
                "confirmed": True,
                "intent": "escalate",
            },
        )
        assert res.status_code == 201
        body = res.json()
        assert ConfirmTicketResponse.model_validate(body).model_dump(mode="json") == body
        assert body["approval_id"] is None
        ticket_id = UUID(body["ticket_id"])
        with Session(engine) as db:
            ticket = db.get(Ticket, ticket_id)
            revision = db.get(Revision, (ticket_id, 1))
            assert ticket.status == "Open"
            assert ticket.support_id == SUPPORT
            assert ticket.support_id != REQUESTER
            assert revision.product == "SyncClient"
            assert revision.symptoms == "Fails to authenticate after restart"
            assert revision.environment == "macOS 15"
            assert revision.attempted_steps == ["Cleared local token cache"]
            assert revision.source_ids == ["kb:sync-reset:v1#0"]
            assert revision.priority == "P1"
            assert revision.response_due_at == ticket.created_at + timedelta(hours=1)
            assert revision.disposition_due_at == ticket.created_at + timedelta(hours=8)
            assert db.scalar(select(Approval.id).where(Approval.ticket_id == ticket_id)) is None
            actions = list(
                db.scalars(
                    select(TicketEvent.action)
                    .where(TicketEvent.ticket_id == ticket_id)
                    .order_by(TicketEvent.occurred_at.asc(), TicketEvent.id.asc())
                )
            )
            assert actions == ["created", "assigned"]
    finally:
        with postgres.connect() as db:
            db.execute(
                "DELETE FROM user_roles WHERE user_id = %s AND role = 'support'",
                (REQUESTER,),
            )


def test_incomplete_and_invalid_drafts_return_422_without_mutations(client, postgres, passwords):
    engine = client.app.state.database.engine
    actor = requester_actor()
    csrf = sign_in(client, passwords, "demo.requester")

    inactive_item = uuid4()
    with postgres.connect() as db:
        db.execute(
            "INSERT INTO equipment_items (id, normalized_name, active) VALUES (%s, %s, false)",
            (inactive_item, f"retired-monitor-{inactive_item}"),
        )

    cases = [
        (DraftPhase.READY_TO_SUBMIT, equipment_fields(quantity=0)),
        (DraftPhase.READY_TO_SUBMIT, equipment_fields(quantity=6)),
        (DraftPhase.READY_TO_SUBMIT, equipment_fields(quantity=True)),
        (DraftPhase.READY_TO_SUBMIT, equipment_fields(quantity="2")),
        (DraftPhase.READY_TO_SUBMIT, equipment_fields(justification="   ")),
        (DraftPhase.READY_TO_SUBMIT, equipment_fields(item_id=str(inactive_item))),
        (DraftPhase.READY_TO_SUBMIT, equipment_fields(item_id=str(uuid4()))),
        (DraftPhase.READY_TO_SUBMIT, equipment_fields(reported_impact="global")),
        (DraftPhase.READY_TO_ESCALATE, {"category": "software", "product": "VPN", "symptoms": " "}),
    ]
    for phase, fields in cases:
        conv_id, turn_id = create_conversation_and_turn(postgres)
        save_draft(
            engine,
            actor,
            conversation_id=conv_id,
            turn_id=turn_id,
            expected_version=None,
            phase=phase,
            validated_fields=fields,
        )
        key = f"invalid-{uuid4()}"
        res = client.post(
            TICKETS,
            headers=write_headers(csrf, key),
            json={"conversation_id": str(conv_id), "draft_version": 1, "confirmed": True},
        )
        assert res.status_code == 422, f"Expected 422 for {fields}, got {res.status_code}"
        with Session(engine) as db:
            assert db.scalar(select(Ticket.id).where(Ticket.conversation_id == conv_id)) is None
            assert db.get(CommandReceipt, (str(REQUESTER), "ticket.confirm_and_create", key)) is None

    # Defensive confirmation-time guards still reject malformed rows inserted outside save_draft.
    for raw_phase, raw_fields, raw_missing, expected_status in (
        ("ready_to_submit", '{"category":"equipment"}', '["justification"]', 422),
        (
            "ready_to_submit",
            '{"category":"software","product":"VPN","symptoms":"Drops"}',
            "[]",
            409,
        ),
    ):
        conv_raw, turn_raw = create_conversation_and_turn(postgres)
        with postgres.connect() as db:
            db.execute(
                """INSERT INTO intake_drafts (conversation_id, version, phase, validated_fields,
                       missing_fields, evidence_refs, turn_id)
                   VALUES (%s, 1, %s, %s::jsonb, %s::jsonb, '[]'::jsonb, %s)""",
                (conv_raw, raw_phase, raw_fields, raw_missing, turn_raw),
            )
        key = f"defensive-{uuid4()}"
        res = client.post(
            TICKETS,
            headers=write_headers(csrf, key),
            json={"conversation_id": str(conv_raw), "draft_version": 1, "confirmed": True},
        )
        assert res.status_code == expected_status
        with Session(engine) as db:
            assert db.scalar(select(Ticket.id).where(Ticket.conversation_id == conv_raw)) is None
            assert db.get(CommandReceipt, (str(REQUESTER), "ticket.confirm_and_create", key)) is None

    # Missing or invalid confirmation / Idempotency-Key returns 422.
    conv_ok, turn_ok = create_conversation_and_turn(postgres)
    save_draft(
        engine,
        actor,
        conversation_id=conv_ok,
        turn_id=turn_ok,
        expected_version=None,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields=equipment_fields(),
    )
    assert (
        client.post(
            TICKETS,
            headers=write_headers(csrf, None),
            json={"conversation_id": str(conv_ok), "draft_version": 1, "confirmed": True},
        ).status_code
        == 422
    )
    assert (
        client.post(
            TICKETS,
            headers=write_headers(csrf, "bad key with spaces"),
            json={"conversation_id": str(conv_ok), "draft_version": 1, "confirmed": True},
        ).status_code
        == 422
    )
    assert (
        client.post(
            TICKETS,
            headers=write_headers(csrf, f"unconfirmed-{uuid4()}"),
            json={"conversation_id": str(conv_ok), "draft_version": 1, "confirmed": False},
        ).status_code
        == 422
    )


def test_unauthorized_and_inaccessible_requests(client, postgres, passwords, monkeypatch):
    engine = client.app.state.database.engine
    actor = requester_actor()
    conv_id, turn_id = create_conversation_and_turn(postgres)
    save_draft(
        engine,
        actor,
        conversation_id=conv_id,
        turn_id=turn_id,
        expected_version=None,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields=equipment_fields(),
    )
    payload = {"conversation_id": str(conv_id), "draft_version": 1, "confirmed": True}

    # Unauthenticated -> 401
    assert (
        client.post(
            TICKETS,
            headers={"Origin": ORIGIN, "Idempotency-Key": f"unauth-{uuid4()}"},
            json=payload,
        ).status_code
        == 401
    )

    # Signed in as requester, bad origin / missing CSRF -> 403
    req_csrf = sign_in(client, passwords, "demo.requester")
    assert (
        client.post(
            TICKETS,
            headers={"Origin": "https://evil.example", "X-CSRF-Token": req_csrf, "Idempotency-Key": f"k-{uuid4()}"},
            json=payload,
        ).status_code
        == 403
    )
    assert (
        client.post(
            TICKETS,
            headers={"Origin": ORIGIN, "Idempotency-Key": f"k-{uuid4()}"},
            json=payload,
        ).status_code
        == 403
    )

    # Nonexistent conversation -> 404
    assert (
        client.post(
            TICKETS,
            headers=write_headers(req_csrf, f"missing-{uuid4()}"),
            json={"conversation_id": str(uuid4()), "draft_version": 1, "confirmed": True},
        ).status_code
        == 404
    )

    # Foreign user without requester role -> 404
    mgr_csrf = sign_in(client, passwords, "demo.manager")
    assert (
        client.post(
            TICKETS,
            headers=write_headers(mgr_csrf, f"mgr-{uuid4()}"),
            json=payload,
        ).status_code
        == 404
    )

    # Foreign user with requester role still cannot confirm someone else's conversation -> 404
    try:
        with postgres.connect() as db:
            db.execute(
                "INSERT INTO user_roles VALUES (%s, 'requester') ON CONFLICT DO NOTHING",
                (SUPPORT,),
            )
        sup_csrf = sign_in(client, passwords, "demo.support")
        assert (
            client.post(
                TICKETS,
                headers=write_headers(sup_csrf, f"foreign-{uuid4()}"),
                json=payload,
            ).status_code
            == 404
        )
    finally:
        with postgres.connect() as db:
            db.execute(
                "DELETE FROM user_roles WHERE user_id = %s AND role = 'requester'",
                (SUPPORT,),
            )

    # Health-only mode (no BROWSER_ORIGIN) does not mount /api/tickets.
    monkeypatch.delenv("BROWSER_ORIGIN", raising=False)
    with TestClient(create_app()) as health_only:
        assert health_only.post(TICKETS, headers={"Origin": ORIGIN}, json=payload).status_code == 403


def test_stale_versions_phase_conflicts_and_duplicate_submissions(client, postgres, passwords):
    engine = client.app.state.database.engine
    actor = requester_actor()
    csrf = sign_in(client, passwords, "demo.requester")

    # 1. Confirming while still in collecting phase -> 409
    conv_id, turn_id = create_conversation_and_turn(postgres)
    save_draft(
        engine,
        actor,
        conversation_id=conv_id,
        turn_id=turn_id,
        expected_version=None,
        phase=DraftPhase.COLLECTING,
        validated_fields=equipment_fields(),
    )
    assert (
        client.post(
            TICKETS,
            headers=write_headers(csrf, f"collect-{uuid4()}"),
            json={"conversation_id": str(conv_id), "draft_version": 1, "confirmed": True},
        ).status_code
        == 409
    )

    # 2. Advance to version 2 (ready_to_submit); confirming stale version 1 -> 409
    save_draft(
        engine,
        actor,
        conversation_id=conv_id,
        turn_id=turn_id,
        expected_version=1,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields=equipment_fields(),
    )
    assert (
        client.post(
            TICKETS,
            headers=write_headers(csrf, f"stale-{uuid4()}"),
            json={"conversation_id": str(conv_id), "draft_version": 1, "confirmed": True},
        ).status_code
        == 409
    )

    # 3. Wrong intent for ready_to_submit -> 409
    assert (
        client.post(
            TICKETS,
            headers=write_headers(csrf, f"intent-{uuid4()}"),
            json={
                "conversation_id": str(conv_id),
                "draft_version": 2,
                "confirmed": True,
                "intent": "escalate",
            },
        ).status_code
        == 409
    )

    # 4. Valid confirmation on version 2 -> 201
    confirm_key = f"confirm-v2-{uuid4()}"
    created = client.post(
        TICKETS,
        headers=write_headers(csrf, confirm_key),
        json={"conversation_id": str(conv_id), "draft_version": 2, "confirmed": True},
    )
    assert created.status_code == 201
    created_body = created.json()

    # 5. Mutate ticket version to verify replay still returns original immutable snapshot.
    with postgres.connect() as db:
        db.execute("UPDATE tickets SET version = 2 WHERE id = %s", (created_body["ticket_id"],))

    replayed = client.post(
        TICKETS,
        headers=write_headers(csrf, confirm_key),
        json={"conversation_id": str(conv_id), "draft_version": 2, "confirmed": True},
    )
    assert replayed.status_code == 201
    assert replayed.json() == created_body
    assert ConfirmTicketResponse.model_validate(replayed.json()).model_dump(mode="json") == created_body

    # 6. Same Idempotency-Key with different input -> 409
    assert (
        client.post(
            TICKETS,
            headers=write_headers(csrf, confirm_key),
            json={"conversation_id": str(conv_id), "draft_version": 1, "confirmed": True},
        ).status_code
        == 409
    )

    # 7. Duplicate confirmation with a new Idempotency-Key -> 409 and no second ticket/approval
    assert (
        client.post(
            TICKETS,
            headers=write_headers(csrf, f"dup-key-{uuid4()}"),
            json={"conversation_id": str(conv_id), "draft_version": 2, "confirmed": True},
        ).status_code
        == 409
    )

    # 8. Replay reauthorization: revoking requester role blocks replay with 404.
    try:
        with postgres.connect() as db:
            db.execute(
                "DELETE FROM user_roles WHERE user_id = %s AND role = 'requester'",
                (REQUESTER,),
            )
        assert (
            client.post(
                TICKETS,
                headers=write_headers(csrf, confirm_key),
                json={"conversation_id": str(conv_id), "draft_version": 2, "confirmed": True},
            ).status_code
            == 404
        )
    finally:
        with postgres.connect() as db:
            db.execute(
                "INSERT INTO user_roles VALUES (%s, 'requester') ON CONFLICT DO NOTHING",
                (REQUESTER,),
            )

    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(Ticket).where(Ticket.conversation_id == conv_id)) == 1
        assert (
            db.scalar(
                select(func.count())
                .select_from(Approval)
                .where(Approval.ticket_id == UUID(created_body["ticket_id"]))
            )
            == 1
        )


def test_invalid_approval_authority_and_self_approval_blocked(client, postgres, passwords):
    engine = client.app.state.database.engine
    actor = requester_actor()
    csrf = sign_in(client, passwords, "demo.requester")

    # Helper for a fresh equipment draft owned by REQUESTER.
    def confirm_fresh_equipment():
        conv_id, turn_id = create_conversation_and_turn(postgres)
        save_draft(
            engine,
            actor,
            conversation_id=conv_id,
            turn_id=turn_id,
            expected_version=None,
            phase=DraftPhase.READY_TO_SUBMIT,
            validated_fields=equipment_fields(),
        )
        return conv_id, client.post(
            TICKETS,
            headers=write_headers(csrf, f"auth-{uuid4()}"),
            json={"conversation_id": str(conv_id), "draft_version": 1, "confirmed": True},
        )

    try:
        # Missing Direct Manager -> 422
        with postgres.connect() as db:
            db.execute("UPDATE users SET manager_id = NULL WHERE id = %s", (REQUESTER,))
        conv1, res1 = confirm_fresh_equipment()
        assert res1.status_code == 422
        assert "Direct Manager" in res1.json()["detail"]

        # Direct Manager lacks approver role -> 422
        with postgres.connect() as db:
            db.execute("UPDATE users SET manager_id = %s WHERE id = %s", (SUPPORT, REQUESTER))
        conv2, res2 = confirm_fresh_equipment()
        assert res2.status_code == 422

        # Direct Manager is inactive -> 422
        with postgres.connect() as db:
            db.execute("UPDATE users SET manager_id = %s WHERE id = %s", (MANAGER, REQUESTER))
            db.execute("UPDATE users SET active = false WHERE id = %s", (MANAGER,))
        conv3, res3 = confirm_fresh_equipment()
        assert res3.status_code == 422

        with Session(engine) as db:
            for cid in (conv1, conv2, conv3):
                assert db.scalar(select(Ticket.id).where(Ticket.conversation_id == cid)) is None
    finally:
        with postgres.connect() as db:
            db.execute("UPDATE users SET active = true WHERE id = %s", (MANAGER,))
            db.execute("UPDATE users SET manager_id = %s WHERE id = %s", (MANAGER, REQUESTER))

    # Access self-approval: Requester owns the application and holds approver role -> 422
    self_app = uuid4()
    no_owner_app = uuid4()
    with postgres.connect() as db:
        db.execute(
            "INSERT INTO applications (id, name, active, owner_id) VALUES (%s, %s, true, %s)",
            (self_app, f"SelfApp-{self_app}", REQUESTER),
        )
        db.execute(
            "INSERT INTO applications (id, name, active, owner_id) VALUES (%s, %s, true, NULL)",
            (no_owner_app, f"NoOwner-{no_owner_app}"),
        )
        for aid in (self_app, no_owner_app):
            db.execute(
                "INSERT INTO access_rules (app_id, level, department) VALUES (%s, 'read_only', 'Operations')",
                (aid,),
            )

    try:
        with postgres.connect() as db:
            db.execute(
                "INSERT INTO user_roles VALUES (%s, 'approver') ON CONFLICT DO NOTHING",
                (REQUESTER,),
            )
        for aid, expected_phrase in (
            (self_app, "self-approval"),
            (no_owner_app, "Application Owner"),
        ):
            conv_id, turn_id = create_conversation_and_turn(postgres)
            save_draft(
                engine,
                actor,
                conversation_id=conv_id,
                turn_id=turn_id,
                expected_version=None,
                phase=DraftPhase.READY_TO_SUBMIT,
                validated_fields={
                    "category": "access",
                    "app_id": str(aid),
                    "level": "read_only",
                    "justification": "Testing authority guards",
                },
            )
            res = client.post(
                TICKETS,
                headers=write_headers(csrf, f"acc-auth-{uuid4()}"),
                json={"conversation_id": str(conv_id), "draft_version": 1, "confirmed": True},
            )
            assert res.status_code == 422
            assert expected_phrase in res.json()["detail"]
            with Session(engine) as db:
                assert db.scalar(select(Ticket.id).where(Ticket.conversation_id == conv_id)) is None
    finally:
        with postgres.connect() as db:
            db.execute(
                "DELETE FROM user_roles WHERE user_id = %s AND role = 'approver'",
                (REQUESTER,),
            )


def test_concurrent_same_key_retries_produce_one_ticket_and_identical_replay(client, postgres):
    engine = client.app.state.database.engine
    actor = requester_actor()
    conv_id, turn_id = create_conversation_and_turn(postgres)
    save_draft(
        engine,
        actor,
        conversation_id=conv_id,
        turn_id=turn_id,
        expected_version=None,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields=equipment_fields(),
    )

    workers = 4
    barrier = Barrier(workers)
    shared_key = f"concurrent-same-{uuid4()}"

    def submit():
        barrier.wait()
        return confirm_and_create(
            engine,
            actor,
            conversation_id=conv_id,
            draft_version=1,
            idempotency_key=shared_key,
            confirmed=True,
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = [future.result() for future in [pool.submit(submit) for _ in range(workers)]]

    assert all(r.http_status == 201 for r in results)
    assert len({r.snapshot["ticket_id"] for r in results}) == 1
    assert len({r.snapshot["approval_id"] for r in results}) == 1
    assert sum(1 for r in results if not r.replayed) == 1
    assert sum(1 for r in results if r.replayed) == workers - 1

    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(Ticket).where(Ticket.conversation_id == conv_id)) == 1
        assert (
            db.scalar(
                select(func.count())
                .select_from(Approval)
                .where(Approval.ticket_id == UUID(results[0].snapshot["ticket_id"]))
            )
            == 1
        )


def test_concurrent_different_keys_on_same_conversation_allow_only_one(client, postgres):
    engine = client.app.state.database.engine
    actor = requester_actor()
    conv_id, turn_id = create_conversation_and_turn(postgres)
    save_draft(
        engine,
        actor,
        conversation_id=conv_id,
        turn_id=turn_id,
        expected_version=None,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields=equipment_fields(),
    )

    workers = 4
    barrier = Barrier(workers)

    def submit(idx: int):
        barrier.wait()
        try:
            res = confirm_and_create(
                engine,
                actor,
                conversation_id=conv_id,
                draft_version=1,
                idempotency_key=f"concurrent-diff-{idx}-{uuid4()}",
                confirmed=True,
            )
            return ("ok", res.snapshot["ticket_id"])
        except Conflict:
            return ("conflict", None)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = [future.result() for future in [pool.submit(submit, i) for i in range(workers)]]

    assert sum(1 for kind, _ in outcomes if kind == "ok") == 1
    assert sum(1 for kind, _ in outcomes if kind == "conflict") == workers - 1
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(Ticket).where(Ticket.conversation_id == conv_id)) == 1


def test_competing_receipt_insert_across_conversations_rolls_back_loser(client, postgres):
    engine = client.app.state.database.engine
    actor = requester_actor()
    conv_a, turn_a = create_conversation_and_turn(postgres)
    conv_b, turn_b = create_conversation_and_turn(postgres)
    for cid, tid in ((conv_a, turn_a), (conv_b, turn_b)):
        save_draft(
            engine,
            actor,
            conversation_id=cid,
            turn_id=tid,
            expected_version=None,
            phase=DraftPhase.READY_TO_SUBMIT,
            validated_fields=equipment_fields(),
        )

    barrier = Barrier(2)
    shared_key = f"competing-key-{uuid4()}"

    def submit(cid: UUID):
        barrier.wait()
        try:
            res = confirm_and_create(
                engine,
                actor,
                conversation_id=cid,
                draft_version=1,
                idempotency_key=shared_key,
                confirmed=True,
            )
            return ("ok", cid, res.snapshot["ticket_id"])
        except Conflict:
            return ("conflict", cid, None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [f.result() for f in (pool.submit(submit, conv_a), pool.submit(submit, conv_b))]

    winners = [o for o in outcomes if o[0] == "ok"]
    losers = [o for o in outcomes if o[0] == "conflict"]
    assert len(winners) == 1
    assert len(losers) == 1
    winner_conv = winners[0][1]
    loser_conv = losers[0][1]

    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(Ticket).where(Ticket.conversation_id == winner_conv)) == 1
        assert db.scalar(select(func.count()).select_from(Ticket).where(Ticket.conversation_id == loser_conv)) == 0
        loser_latest = get_latest_draft(engine, actor, loser_conv)
        assert loser_latest is not None
        assert loser_latest.version == 1
        assert loser_latest.phase == DraftPhase.READY_TO_SUBMIT


def test_transaction_rollback_leaves_no_partial_records(client, postgres, monkeypatch):
    engine = client.app.state.database.engine
    actor = requester_actor()
    conv_id, turn_id = create_conversation_and_turn(postgres)
    save_draft(
        engine,
        actor,
        conversation_id=conv_id,
        turn_id=turn_id,
        expected_version=None,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields=equipment_fields(),
    )

    real_record_receipt = intake_service.record_receipt

    def boom(*args, **kwargs):
        raise RuntimeError("Simulated mid-transaction failure after ticket/revision/approval flush")

    monkeypatch.setattr(intake_service, "record_receipt", boom)
    key = f"rollback-{uuid4()}"
    with pytest.raises(RuntimeError, match="Simulated mid-transaction failure"):
        confirm_and_create(
            engine,
            actor,
            conversation_id=conv_id,
            draft_version=1,
            idempotency_key=key,
            confirmed=True,
        )

    with Session(engine) as db:
        assert db.scalar(select(Ticket.id).where(Ticket.conversation_id == conv_id)) is None
        assert db.get(CommandReceipt, (str(REQUESTER), "ticket.confirm_and_create", key)) is None
        latest = get_latest_draft(engine, actor, conv_id)
        assert latest is not None and latest.version == 1 and latest.phase == DraftPhase.READY_TO_SUBMIT

    # Restore receipt writer and verify retry with the same key succeeds cleanly.
    monkeypatch.setattr(intake_service, "record_receipt", real_record_receipt)
    recovered = confirm_and_create(
        engine,
        actor,
        conversation_id=conv_id,
        draft_version=1,
        idempotency_key=key,
        confirmed=True,
    )
    assert recovered.http_status == 201
    assert recovered.replayed is False
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(Ticket).where(Ticket.conversation_id == conv_id)) == 1


def test_cross_user_receipt_replay_isolated_by_principal(client, postgres, passwords):
    engine = client.app.state.database.engine
    requester = requester_actor()
    conv_a, turn_a = create_conversation_and_turn(postgres, owner_id=REQUESTER)
    save_draft(
        engine,
        requester,
        conversation_id=conv_a,
        turn_id=turn_a,
        expected_version=None,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields=equipment_fields(),
    )

    shared_key = f"cross-user-key-{uuid4()}"
    req_csrf = sign_in(client, passwords, "demo.requester")
    first = client.post(
        TICKETS,
        headers=write_headers(req_csrf, shared_key),
        json={"conversation_id": str(conv_a), "draft_version": 1, "confirmed": True},
    )
    assert first.status_code == 201
    first_body = first.json()
    assert ConfirmTicketResponse.model_validate(first_body).model_dump(mode="json") == first_body

    try:
        with postgres.connect() as db:
            db.execute(
                "INSERT INTO user_roles VALUES (%s, 'requester') ON CONFLICT DO NOTHING",
                (SUPPORT,),
            )
            db.execute("UPDATE users SET manager_id = %s WHERE id = %s", (MANAGER, SUPPORT))

        support_requester = Actor(SUPPORT, "Demo Support", frozenset({Role.REQUESTER, Role.SUPPORT}))
        conv_b, turn_b = create_conversation_and_turn(postgres, owner_id=SUPPORT)
        save_draft(
            engine,
            support_requester,
            conversation_id=conv_b,
            turn_id=turn_b,
            expected_version=None,
            phase=DraftPhase.READY_TO_SUBMIT,
            validated_fields=equipment_fields(quantity=1, justification="Second user headset"),
        )

        sup_csrf = sign_in(client, passwords, "demo.support")
        # Attempting to replay User A's conversation with User A's key must return 404.
        foreign_replay = client.post(
            TICKETS,
            headers=write_headers(sup_csrf, shared_key),
            json={"conversation_id": str(conv_a), "draft_version": 1, "confirmed": True},
        )
        assert foreign_replay.status_code == 404

        # Using the same Idempotency-Key on User B's own conversation creates an independent ticket.
        second = client.post(
            TICKETS,
            headers=write_headers(sup_csrf, shared_key),
            json={"conversation_id": str(conv_b), "draft_version": 1, "confirmed": True},
        )
        assert second.status_code == 201
        second_body = second.json()
        assert ConfirmTicketResponse.model_validate(second_body).model_dump(mode="json") == second_body
        assert second_body["ticket_id"] != first_body["ticket_id"]
        assert second_body["approval_id"] != first_body["approval_id"]

        # Each user's replay remains isolated and identical to their own original snapshot.
        sup_replay = client.post(
            TICKETS,
            headers=write_headers(sup_csrf, shared_key),
            json={"conversation_id": str(conv_b), "draft_version": 1, "confirmed": True},
        )
        assert sup_replay.status_code == 201
        assert sup_replay.json() == second_body

        req_csrf_again = sign_in(client, passwords, "demo.requester")
        req_replay = client.post(
            TICKETS,
            headers=write_headers(req_csrf_again, shared_key),
            json={"conversation_id": str(conv_a), "draft_version": 1, "confirmed": True},
        )
        assert req_replay.status_code == 201
        assert req_replay.json() == first_body
    finally:
        with postgres.connect() as db:
            db.execute("UPDATE users SET manager_id = NULL WHERE id = %s", (SUPPORT,))
            db.execute(
                "DELETE FROM user_roles WHERE user_id = %s AND role = 'requester'",
                (SUPPORT,),
            )


def test_concurrent_draft_edit_vs_confirmation_serializes_cleanly(client, postgres):
    engine = client.app.state.database.engine
    actor = requester_actor()

    for iteration in range(6):
        conv_id, turn_id = create_conversation_and_turn(postgres)
        save_draft(
            engine,
            actor,
            conversation_id=conv_id,
            turn_id=turn_id,
            expected_version=None,
            phase=DraftPhase.READY_TO_SUBMIT,
            validated_fields=equipment_fields(quantity=1),
        )
        barrier = Barrier(2)

        def edit_draft():
            barrier.wait()
            try:
                draft = save_draft(
                    engine,
                    actor,
                    conversation_id=conv_id,
                    turn_id=turn_id,
                    expected_version=1,
                    phase=DraftPhase.READY_TO_SUBMIT,
                    validated_fields=equipment_fields(quantity=3),
                )
                return ("ok", draft.version)
            except Conflict:
                return ("conflict", None)

        def confirm_draft():
            barrier.wait()
            try:
                res = confirm_and_create(
                    engine,
                    actor,
                    conversation_id=conv_id,
                    draft_version=1,
                    idempotency_key=f"race-edit-confirm-{iteration}-{uuid4()}",
                    confirmed=True,
                )
                return ("ok", res.snapshot["ticket_id"])
            except Conflict:
                return ("conflict", None)

        with ThreadPoolExecutor(max_workers=2) as pool:
            edit_future = pool.submit(edit_draft)
            confirm_future = pool.submit(confirm_draft)
            edit_outcome = edit_future.result()
            confirm_outcome = confirm_future.result()

        assert (edit_outcome[0], confirm_outcome[0]) in {("ok", "conflict"), ("conflict", "ok")}
        latest = get_latest_draft(engine, actor, conv_id)
        assert latest is not None and latest.version == 2

        with Session(engine) as db:
            ticket_count = db.scalar(
                select(func.count()).select_from(Ticket).where(Ticket.conversation_id == conv_id)
            )
            if confirm_outcome[0] == "ok":
                assert ticket_count == 1
                assert latest.phase == DraftPhase.SUBMITTED
                rev = db.get(Revision, (UUID(confirm_outcome[1]), 1))
                assert rev is not None and rev.quantity == 1
            else:
                assert ticket_count == 0
                assert latest.phase == DraftPhase.READY_TO_SUBMIT
                assert latest.validated_fields["quantity"] == 3

        if edit_outcome[0] == "ok":
            # Confirming the updated version 2 succeeds with the edited quantity.
            confirmed_v2 = confirm_and_create(
                engine,
                actor,
                conversation_id=conv_id,
                draft_version=2,
                idempotency_key=f"race-confirm-v2-{iteration}-{uuid4()}",
                confirmed=True,
            )
            assert confirmed_v2.http_status == 201
            with Session(engine) as db:
                rev = db.get(Revision, (UUID(confirmed_v2.snapshot["ticket_id"]), 1))
                assert rev is not None and rev.quantity == 3
