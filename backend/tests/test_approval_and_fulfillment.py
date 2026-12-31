"""PostgreSQL and FastAPI integration tests for T07 approval decisions and equipment fulfillment."""

from concurrent.futures import ThreadPoolExecutor
import secrets
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from postgres_fixture import disposable_postgres
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.approvals import ApprovalDecisionResponse
from app.api.support_actions import SupportActionResponse
from app.db.demo_password import ACCOUNTS, set_password
from app.db.initialize import initialize
from app.db.models import (
    AccessGrant,
    Approval,
    CommandReceipt,
    EquipmentAllocation,
    Ticket,
    TicketEvent,
)
from app.db.seed import ASSET, HEADSET, MANAGER, REQUESTER, SUPPORT, seed
from app.main import create_app
from app.services import approvals as approvals_service
from app.services import fulfillment as fulfillment_service
from app.services.approvals import (
    MAX_REASON_LENGTH,
    get_assigned_approval,
    list_assigned_approvals,
    record_decision,
)
from app.services.authorization import Actor, Conflict, Inaccessible, Role
from app.services.credentials import PASSWORDS
from app.services.fulfillment import execute_equipment_support_action
from app.services.intake import DraftPhase, InvalidInput, confirm_and_create, save_draft

ORIGIN = "http://127.0.0.1:3000"
LOGIN = "/api/auth/login"
TICKETS = "/api/tickets"
APPROVALS = "/api/approvals"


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


def sign_in(client, passwords, login):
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


def create_item_with_assets(postgres, *, count: int, active: bool = True) -> tuple[UUID, list[UUID]]:
    item_id = uuid4()
    asset_ids: list[UUID] = []
    with postgres.connect() as db:
        db.execute(
            "INSERT INTO equipment_items (id, normalized_name, active) VALUES (%s, %s, %s)",
            (item_id, f"item-{item_id}", active),
        )
        for index in range(count):
            asset_id = uuid4()
            db.execute(
                "INSERT INTO assets (id, asset_tag, item_id) VALUES (%s, %s, %s)",
                (asset_id, f"TAG-{item_id.hex[:8]}-{index}", item_id),
            )
            asset_ids.append(asset_id)
    return item_id, sorted(asset_ids)


def create_pending_equipment_ticket(
    engine,
    postgres,
    *,
    item_id: UUID,
    quantity: int = 1,
    requester_id: UUID = REQUESTER,
) -> tuple[UUID, UUID]:
    conversation_id = uuid4()
    turn_id = uuid4()
    with postgres.connect() as db:
        db.execute(
            "INSERT INTO conversations (id, requester_id) VALUES (%s, %s)",
            (conversation_id, requester_id),
        )
        db.execute(
            "INSERT INTO intake_turns (conversation_id, turn_id, deadline_at) "
            "VALUES (%s, %s, now() + interval '45 seconds')",
            (conversation_id, turn_id),
        )
    actor = Actor(requester_id, "Requester", frozenset({Role.REQUESTER}))
    save_draft(
        engine,
        actor,
        conversation_id=conversation_id,
        turn_id=turn_id,
        expected_version=None,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields={
            "category": "equipment",
            "item_id": str(item_id),
            "quantity": quantity,
            "justification": "Required for daily engineering work",
        },
    )
    created = confirm_and_create(
        engine,
        actor,
        conversation_id=conversation_id,
        draft_version=1,
        idempotency_key=f"confirm-{uuid4()}",
        confirmed=True,
    )
    assert created.http_status == 201
    return UUID(created.snapshot["ticket_id"]), UUID(created.snapshot["approval_id"])


def create_user_with_role(
    postgres,
    *,
    login_prefix: str,
    roles: tuple[str, ...],
    department: str = "Operations",
    manager_id: UUID | None = None,
    active: bool = True,
) -> tuple[UUID, str, str]:
    user_id = uuid4()
    login = f"{login_prefix}.{user_id.hex[:8]}"
    password = secrets.token_urlsafe(24)
    with postgres.connect() as db:
        db.execute(
            """INSERT INTO users (id, login, display_name, password_hash, active, department, manager_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (user_id, login, login_prefix, PASSWORDS.hash(password), active, department, manager_id),
        )
        for role in roles:
            db.execute("INSERT INTO user_roles (user_id, role) VALUES (%s, %s)", (user_id, role))
    return user_id, login, password


def test_equipment_vertical_slice_approve_start_complete_and_replays(client, postgres, passwords):
    engine = client.app.state.database.engine
    item_id, asset_ids = create_item_with_assets(postgres, count=2)
    ticket_id, approval_id = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=2
    )

    # Non-approvers cannot see the approval queue item.
    sign_in(client, passwords, "demo.requester")
    assert client.get(APPROVALS).json() == []
    assert client.get(f"{APPROVALS}/{approval_id}").status_code == 404

    sign_in(client, passwords, "demo.support")
    assert client.get(APPROVALS).json() == []
    assert client.get(f"{APPROVALS}/{approval_id}").status_code == 404

    # Direct Manager sees the pending approval with sanitized details and allowed actions.
    mgr_csrf = sign_in(client, passwords, "demo.manager")
    queue = client.get(APPROVALS)
    assert queue.status_code == 200
    assert any(item["approval_id"] == str(approval_id) for item in queue.json())

    detail_res = client.get(f"{APPROVALS}/{approval_id}")
    assert detail_res.status_code == 200
    detail = detail_res.json()
    assert detail["approval_id"] == str(approval_id)
    assert detail["ticket_id"] == str(ticket_id)
    assert detail["category"] == "equipment"
    assert detail["revision"] == 1
    assert detail["current_rev"] == 1
    assert detail["ticket_version"] == 1
    assert detail["decision"] == "pending"
    assert detail["decision_reason"] is None
    assert detail["decided_at"] is None
    assert detail["invalidated_at"] is None
    assert detail["requester_id"] == str(REQUESTER)
    assert detail["requester_display_name"] == "Demo Requester"
    assert detail["quantity"] == 2
    assert detail["allowed_actions"] == ["approve", "reject"]
    for excluded in ("conversation_id", "draft_version", "login", "department", "audit_details"):
        assert excluded not in detail

    # Approve and hand off to eligible Support User distinct from Requester.
    approve_key = f"approve-{uuid4()}"
    approved = client.post(
        f"{APPROVALS}/{approval_id}/decision",
        headers=write_headers(mgr_csrf, approve_key),
        json={"decision": "approve", "revision": 1, "ticket_version": 1},
    )
    assert approved.status_code == 200
    approved_body = approved.json()
    assert ApprovalDecisionResponse.model_validate(approved_body).model_dump(mode="json") == approved_body
    assert approved_body == {
        "approval_id": str(approval_id),
        "ticket_id": str(ticket_id),
        "revision": 1,
        "ticket_version": 2,
        "result_code": "approved",
    }
    # Queue stays pending-only, while authorized Approver can reload decided detail with no actions.
    assert all(item["approval_id"] != str(approval_id) for item in client.get(APPROVALS).json())
    reloaded = client.get(f"{APPROVALS}/{approval_id}")
    assert reloaded.status_code == 200
    reloaded_body = reloaded.json()
    assert reloaded_body["decision"] == "approved"
    assert reloaded_body["decided_at"] is not None
    assert reloaded_body["ticket_status"] == "Approved"
    assert reloaded_body["ticket_version"] == 2
    assert reloaded_body["allowed_actions"] == []

    with Session(engine) as db:
        ticket = db.get(Ticket, ticket_id)
        approval = db.get(Approval, approval_id)
        assert ticket.status == "Approved"
        assert ticket.version == 2
        assert ticket.support_id == SUPPORT
        assert ticket.support_id != REQUESTER
        assert ticket.fulfillment_started_at is None
        assert approval.decision == "approved"
        assert approval.decided_at is not None
        # T09 ends at support handoff, before manual work starts.
        assert approval.workflow_consumed_at is not None

    # Assigned Support User starts fulfillment.
    sup_csrf = sign_in(client, passwords, "demo.support")
    start_key = f"start-{uuid4()}"
    started = client.post(
        f"{TICKETS}/{ticket_id}/support-actions",
        headers=write_headers(sup_csrf, start_key),
        json={"action": "start", "revision": 1, "ticket_version": 2},
    )
    assert started.status_code == 200
    started_body = started.json()
    assert SupportActionResponse.model_validate(started_body).model_dump(mode="json") == started_body
    assert started_body == {
        "ticket_id": str(ticket_id),
        "approval_id": str(approval_id),
        "revision": 1,
        "ticket_version": 3,
        "result_code": "in_progress",
    }

    with Session(engine) as db:
        ticket = db.get(Ticket, ticket_id)
        assert ticket.status == "In progress"
        assert ticket.version == 3
        first_started_at = ticket.fulfillment_started_at
        assert first_started_at is not None

    # Assigned Support User completes fulfillment and allocates both assets atomically.
    complete_key = f"complete-{uuid4()}"
    completed = client.post(
        f"{TICKETS}/{ticket_id}/support-actions",
        headers=write_headers(sup_csrf, complete_key),
        json={"action": "complete", "revision": 1, "ticket_version": 3},
    )
    assert completed.status_code == 200
    completed_body = completed.json()
    assert SupportActionResponse.model_validate(completed_body).model_dump(mode="json") == completed_body
    assert completed_body == {
        "ticket_id": str(ticket_id),
        "approval_id": str(approval_id),
        "revision": 1,
        "ticket_version": 4,
        "result_code": "fulfilled",
    }

    with Session(engine) as db:
        ticket = db.get(Ticket, ticket_id)
        assert ticket.status == "Fulfilled"
        assert ticket.version == 4
        assert ticket.fulfillment_started_at == first_started_at
        allocations = list(
            db.scalars(
                select(EquipmentAllocation)
                .where(EquipmentAllocation.ticket_id == ticket_id)
                .order_by(EquipmentAllocation.asset_id.asc())
            )
        )
        assert [row.asset_id for row in allocations] == asset_ids
        assert all(
            row.item_id == item_id and row.requester_id == REQUESTER and row.rev == 1
            for row in allocations
        )
        actions = list(
            db.scalars(
                select(TicketEvent.action)
                .where(TicketEvent.ticket_id == ticket_id)
                .order_by(TicketEvent.occurred_at.asc(), TicketEvent.id.asc())
            )
        )
        assert actions == [
            "created",
            "approval_requested",
            "approved",
            "assigned",
            "started",
            "fulfillment_attempted",
            "fulfilled",
        ]

    # Idempotent replays of start, complete, and approve all return original snapshots.
    replay_start = client.post(
        f"{TICKETS}/{ticket_id}/support-actions",
        headers=write_headers(sup_csrf, start_key),
        json={"action": "start", "revision": 1, "ticket_version": 2},
    )
    assert replay_start.status_code == 200 and replay_start.json() == started_body

    replay_complete = client.post(
        f"{TICKETS}/{ticket_id}/support-actions",
        headers=write_headers(sup_csrf, complete_key),
        json={"action": "complete", "revision": 1, "ticket_version": 3},
    )
    assert replay_complete.status_code == 200 and replay_complete.json() == completed_body

    # Reusing a support-action key with changed input returns 409.
    assert (
        client.post(
            f"{TICKETS}/{ticket_id}/support-actions",
            headers=write_headers(sup_csrf, complete_key),
            json={"action": "complete", "revision": 1, "ticket_version": 4},
        ).status_code
        == 409
    )

    mgr_csrf = sign_in(client, passwords, "demo.manager")
    replay_approve = client.post(
        f"{APPROVALS}/{approval_id}/decision",
        headers=write_headers(mgr_csrf, approve_key),
        json={"decision": "approve", "revision": 1, "ticket_version": 1},
    )
    assert replay_approve.status_code == 200 and replay_approve.json() == approved_body

    assert (
        client.post(
            f"{APPROVALS}/{approval_id}/decision",
            headers=write_headers(mgr_csrf, approve_key),
            json={"decision": "reject", "revision": 1, "ticket_version": 1, "reason": "Too late"},
        ).status_code
        == 409
    )

    # Replay reauthorization: revoking role or changing support assignment blocks replay with 404.
    try:
        with postgres.connect() as db:
            db.execute(
                "DELETE FROM user_roles WHERE user_id = %s AND role = 'approver'",
                (MANAGER,),
            )
        assert (
            client.post(
                f"{APPROVALS}/{approval_id}/decision",
                headers=write_headers(mgr_csrf, approve_key),
                json={"decision": "approve", "revision": 1, "ticket_version": 1},
            ).status_code
            == 404
        )
    finally:
        with postgres.connect() as db:
            db.execute(
                "INSERT INTO user_roles VALUES (%s, 'approver') ON CONFLICT DO NOTHING",
                (MANAGER,),
            )

    sup_csrf = sign_in(client, passwords, "demo.support")
    try:
        with postgres.connect() as db:
            db.execute(
                "DELETE FROM user_roles WHERE user_id = %s AND role = 'support'",
                (SUPPORT,),
            )
        assert (
            client.post(
                f"{TICKETS}/{ticket_id}/support-actions",
                headers=write_headers(sup_csrf, complete_key),
                json={"action": "complete", "revision": 1, "ticket_version": 3},
            ).status_code
            == 404
        )
    finally:
        with postgres.connect() as db:
            db.execute(
                "INSERT INTO user_roles VALUES (%s, 'support') ON CONFLICT DO NOTHING",
                (SUPPORT,),
            )


def test_rejection_requires_reason_and_blocks_fulfillment(client, postgres, passwords):
    engine = client.app.state.database.engine
    item_id, _ = create_item_with_assets(postgres, count=1)
    ticket_id, approval_id = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1
    )

    mgr_csrf = sign_in(client, passwords, "demo.manager")
    # Missing or blank rejection reason returns 422 without mutating state.
    for payload in (
        {"decision": "reject", "revision": 1, "ticket_version": 1},
        {"decision": "reject", "revision": 1, "ticket_version": 1, "reason": "   "},
    ):
        assert (
            client.post(
                f"{APPROVALS}/{approval_id}/decision",
                headers=write_headers(mgr_csrf, f"bad-rej-{uuid4()}"),
                json=payload,
            ).status_code
            == 422
        )

    rej_key = f"reject-{uuid4()}"
    rejected = client.post(
        f"{APPROVALS}/{approval_id}/decision",
        headers=write_headers(mgr_csrf, rej_key),
        json={"decision": "reject", "revision": 1, "ticket_version": 1, "reason": "Budget freeze"},
    )
    assert rejected.status_code == 200
    body = rejected.json()
    assert ApprovalDecisionResponse.model_validate(body).model_dump(mode="json") == body
    assert body["result_code"] == "rejected"
    assert body["ticket_version"] == 2

    with Session(engine) as db:
        ticket = db.get(Ticket, ticket_id)
        approval = db.get(Approval, approval_id)
        assert ticket.status == "Rejected"
        assert ticket.support_id is None
        assert approval.decision == "rejected"
        assert approval.reason == "Budget freeze"
        assert approval.decided_at is not None
        last_event = db.scalar(
            select(TicketEvent)
            .where(TicketEvent.ticket_id == ticket_id, TicketEvent.action == "rejected")
        )
        assert last_event is not None and last_event.public_note == "Budget freeze"

    # A second decision with a new key returns 409, and fulfillment cannot run.
    assert (
        client.post(
            f"{APPROVALS}/{approval_id}/decision",
            headers=write_headers(mgr_csrf, f"late-approve-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 2},
        ).status_code
        == 409
    )

    sup_csrf = sign_in(client, passwords, "demo.support")
    assert (
        client.post(
            f"{TICKETS}/{ticket_id}/support-actions",
            headers=write_headers(sup_csrf, f"rej-start-{uuid4()}"),
            json={"action": "start", "revision": 1, "ticket_version": 2},
        ).status_code
        == 404
    )


def test_access_approval_records_decision_and_fulfills_after_commit(client, postgres, passwords):
    engine = client.app.state.database.engine
    app_id = uuid4()
    conv_id = uuid4()
    turn_id = uuid4()
    with postgres.connect() as db:
        db.execute(
            "INSERT INTO applications (id, name, active, owner_id) VALUES (%s, %s, true, %s)",
            (app_id, f"Billing-{app_id}", MANAGER),
        )
        db.execute(
            "INSERT INTO access_rules (app_id, level, department) VALUES (%s, 'read_only', 'Operations')",
            (app_id,),
        )
        db.execute("INSERT INTO conversations (id, requester_id) VALUES (%s, %s)", (conv_id, REQUESTER))
        db.execute(
            "INSERT INTO intake_turns (conversation_id, turn_id, deadline_at) "
            "VALUES (%s, %s, now() + interval '45 seconds')",
            (conv_id, turn_id),
        )

    req_actor = Actor(REQUESTER, "Demo Requester", frozenset({Role.REQUESTER}))
    save_draft(
        engine,
        req_actor,
        conversation_id=conv_id,
        turn_id=turn_id,
        expected_version=None,
        phase=DraftPhase.READY_TO_SUBMIT,
        validated_fields={
            "category": "access",
            "app_id": str(app_id),
            "level": "read_only",
            "justification": "Audit reconciliation",
        },
    )
    created = confirm_and_create(
        engine,
        req_actor,
        conversation_id=conv_id,
        draft_version=1,
        idempotency_key=f"access-confirm-{uuid4()}",
        confirmed=True,
    )
    ticket_id = UUID(created.snapshot["ticket_id"])
    approval_id = UUID(created.snapshot["approval_id"])

    mgr_csrf = sign_in(client, passwords, "demo.manager")
    res = client.post(
        f"{APPROVALS}/{approval_id}/decision",
        headers=write_headers(mgr_csrf, f"access-approve-{uuid4()}"),
        json={"decision": "approve", "revision": 1, "ticket_version": 1},
    )
    assert res.status_code == 200
    assert res.json()["result_code"] == "approved"

    with Session(engine) as db:
        ticket = db.get(Ticket, ticket_id)
        approval = db.get(Approval, approval_id)
        assert ticket.status == "Fulfilled"
        assert ticket.support_id is None
        assert approval.decision == "approved"
        assert approval.workflow_consumed_at is not None
        assert db.get(AccessGrant, ticket_id).rev == 1


def test_preapproval_denial_unauthorized_actions_and_invalid_transitions(client, postgres, passwords):
    engine = client.app.state.database.engine
    item_id, _ = create_item_with_assets(postgres, count=1)
    ticket_id, approval_id = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1
    )

    # Unauthenticated -> 401.
    assert (
        client.post(
            f"{APPROVALS}/{approval_id}/decision",
            headers={"Origin": ORIGIN, "Idempotency-Key": f"unauth-{uuid4()}"},
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 401
    )
    assert (
        client.post(
            f"{TICKETS}/{ticket_id}/support-actions",
            headers={"Origin": ORIGIN, "Idempotency-Key": f"unauth-{uuid4()}"},
            json={"action": "start", "revision": 1, "ticket_version": 1},
        ).status_code
        == 401
    )

    # Wrong approver / non-approver -> 404.
    sup_csrf = sign_in(client, passwords, "demo.support")
    assert (
        client.post(
            f"{APPROVALS}/{approval_id}/decision",
            headers=write_headers(sup_csrf, f"wrong-app-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 404
    )

    # Preapproval denial: even if a Support User is assigned on a Pending approval ticket, start/complete -> 409.
    with postgres.connect() as db:
        db.execute("UPDATE tickets SET support_id = %s WHERE id = %s", (SUPPORT, ticket_id))
    for action in ("start", "complete"):
        assert (
            client.post(
                f"{TICKETS}/{ticket_id}/support-actions",
                headers=write_headers(sup_csrf, f"preapproval-{action}-{uuid4()}"),
                json={"action": action, "revision": 1, "ticket_version": 1},
            ).status_code
            == 409
        )
    with postgres.connect() as db:
        db.execute("UPDATE tickets SET support_id = NULL WHERE id = %s", (ticket_id,))

    # Stale revision or version on decision -> 409; missing Idempotency-Key -> 422.
    mgr_csrf = sign_in(client, passwords, "demo.manager")
    assert (
        client.post(
            f"{APPROVALS}/{approval_id}/decision",
            headers=write_headers(mgr_csrf, None),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 422
    )
    for bad_rev, bad_ver in ((2, 1), (1, 2)):
        assert (
            client.post(
                f"{APPROVALS}/{approval_id}/decision",
                headers=write_headers(mgr_csrf, f"stale-dec-{uuid4()}"),
                json={"decision": "approve", "revision": bad_rev, "ticket_version": bad_ver},
            ).status_code
            == 409
        )

    # Approve properly -> ticket becomes Approved (version 2) assigned to SUPPORT.
    assert (
        client.post(
            f"{APPROVALS}/{approval_id}/decision",
            headers=write_headers(mgr_csrf, f"ok-app-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 200
    )

    # Complete before start -> 409; stale version on start -> 409.
    sup_csrf = sign_in(client, passwords, "demo.support")
    assert (
        client.post(
            f"{TICKETS}/{ticket_id}/support-actions",
            headers=write_headers(sup_csrf, f"skip-start-{uuid4()}"),
            json={"action": "complete", "revision": 1, "ticket_version": 2},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"{TICKETS}/{ticket_id}/support-actions",
            headers=write_headers(sup_csrf, f"stale-start-{uuid4()}"),
            json={"action": "start", "revision": 1, "ticket_version": 1},
        ).status_code
        == 409
    )

    # Another Support User who is not assigned receives 404.
    other_sup_id, other_sup_login, other_sup_pw = create_user_with_role(
        postgres, login_prefix="other.support", roles=("support",)
    )
    other_csrf = sign_in(client, {other_sup_login: other_sup_pw}, other_sup_login)
    assert (
        client.post(
            f"{TICKETS}/{ticket_id}/support-actions",
            headers=write_headers(other_csrf, f"unassigned-{uuid4()}"),
            json={"action": "start", "revision": 1, "ticket_version": 2},
        ).status_code
        == 404
    )
    with postgres.connect() as db:
        db.execute("UPDATE users SET active = false WHERE id = %s", (other_sup_id,))


def test_self_approval_and_self_assignment_prevented(client, postgres, passwords):
    engine = client.app.state.database.engine
    item_id, _ = create_item_with_assets(postgres, count=1)

    # Create a dedicated requester who also holds the support role; approval must assign SUPPORT, not self.
    dual_id, _, _ = create_user_with_role(
        postgres,
        login_prefix="dual.requester",
        roles=("requester", "support"),
        manager_id=MANAGER,
    )
    ticket_id, approval_id = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1, requester_id=dual_id
    )
    mgr_csrf = sign_in(client, passwords, "demo.manager")
    approved = client.post(
        f"{APPROVALS}/{approval_id}/decision",
        headers=write_headers(mgr_csrf, f"dual-approve-{uuid4()}"),
        json={"decision": "approve", "revision": 1, "ticket_version": 1},
    )
    assert approved.status_code == 200
    with Session(engine) as db:
        ticket = db.get(Ticket, ticket_id)
        assert ticket.support_id is not None
        assert ticket.support_id != dual_id

    # If the only active Support User is the Requester, approval handoff is blocked (422).
    with postgres.connect() as db:
        db.execute("UPDATE users SET active = false WHERE id = %s", (SUPPORT,))
    try:
        ticket2_id, approval2_id = create_pending_equipment_ticket(
            engine, postgres, item_id=item_id, quantity=1, requester_id=dual_id
        )
        blocked = client.post(
            f"{APPROVALS}/{approval2_id}/decision",
            headers=write_headers(mgr_csrf, f"no-support-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        )
        assert blocked.status_code == 422
        with Session(engine) as db:
            assert db.get(Ticket, ticket2_id).status == "Pending approval"
            assert db.get(Approval, approval2_id).decision == "pending"
    finally:
        with postgres.connect() as db:
            db.execute("UPDATE users SET active = true WHERE id = %s", (SUPPORT,))
            db.execute("UPDATE users SET active = false WHERE id = %s", (dual_id,))

    # Self-approval guard: synthetic approval pointing to Requester with approver role -> 404.
    with postgres.connect() as db:
        db.execute(
            "INSERT INTO user_roles VALUES (%s, 'approver') ON CONFLICT DO NOTHING",
            (REQUESTER,),
        )
        self_ticket = db.execute(
            """INSERT INTO tickets (requester_id, category, status, current_rev, version)
               VALUES (%s, 'equipment', 'Pending approval', 1, 1) RETURNING id""",
            (REQUESTER,),
        ).fetchone()[0]
        db.execute(
            """INSERT INTO revisions (ticket_id, rev, author_id, category, item_id, quantity,
                   justification, priority, policy_version, response_due_at, disposition_due_at)
               VALUES (%s, 1, %s, 'equipment', %s, 1, 'Self check', 'P4', 'v1', now(), now())""",
            (self_ticket, REQUESTER, HEADSET),
        )
        self_approval = db.execute(
            """INSERT INTO approvals (ticket_id, rev, approver_id, decision)
               VALUES (%s, 1, %s, 'pending') RETURNING id""",
            (self_ticket, REQUESTER),
        ).fetchone()[0]
    try:
        req_csrf = sign_in(client, passwords, "demo.requester")
        assert (
            client.post(
                f"{APPROVALS}/{self_approval}/decision",
                headers=write_headers(req_csrf, f"self-app-{uuid4()}"),
                json={"decision": "approve", "revision": 1, "ticket_version": 1},
            ).status_code
            == 404
        )
    finally:
        with postgres.connect() as db:
            db.execute(
                "DELETE FROM user_roles WHERE user_id = %s AND role = 'approver'",
                (REQUESTER,),
            )


def test_authority_change_repairs_pending_route_and_pre_fulfillment_revalidation(
    client, postgres, passwords
):
    engine = client.app.state.database.engine
    item_id, _ = create_item_with_assets(postgres, count=2)
    new_mgr_id, new_mgr_login, new_mgr_pw = create_user_with_role(
        postgres, login_prefix="new.manager", roles=("approver",)
    )

    # 1. Authority change while Pending approval: old manager gets 404 and route repairs to new manager.
    emp1_id, _, _ = create_user_with_role(
        postgres, login_prefix="emp.reroute1", roles=("requester",), manager_id=MANAGER
    )
    ticket1_id, old_approval_id = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1, requester_id=emp1_id
    )
    with postgres.connect() as db:
        db.execute("UPDATE users SET manager_id = %s WHERE id = %s", (new_mgr_id, emp1_id))

    mgr_csrf = sign_in(client, passwords, "demo.manager")
    stale_res = client.post(
        f"{APPROVALS}/{old_approval_id}/decision",
        headers=write_headers(mgr_csrf, f"stale-mgr-{uuid4()}"),
        json={"decision": "approve", "revision": 1, "ticket_version": 1},
    )
    assert stale_res.status_code == 404

    with Session(engine) as db:
        old_app = db.get(Approval, old_approval_id)
        assert old_app.invalidated_at is not None
        assert old_app.decision == "pending"
        replacement = db.scalar(
            select(Approval).where(
                Approval.ticket_id == ticket1_id, Approval.invalidated_at.is_(None)
            )
        )
        assert replacement is not None
        assert replacement.approver_id == new_mgr_id
        assert replacement.rev == 1
        assert db.get(Ticket, ticket1_id).status == "Pending approval"
        assert db.get(Ticket, ticket1_id).version == 2
        replacement_id = replacement.id

    new_mgr_csrf = sign_in(client, {new_mgr_login: new_mgr_pw}, new_mgr_login)
    assert (
        client.post(
            f"{APPROVALS}/{replacement_id}/decision",
            headers=write_headers(new_mgr_csrf, f"new-mgr-ok-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 2},
        ).status_code
        == 200
    )

    # 2. Authority change AFTER approval BEFORE start -> start returns reapproval_required and Pending approval.
    emp2_id, _, _ = create_user_with_role(
        postgres, login_prefix="emp.reroute2", roles=("requester",), manager_id=MANAGER
    )
    ticket2_id, approval2_id = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1, requester_id=emp2_id
    )
    mgr_csrf = sign_in(client, passwords, "demo.manager")
    assert (
        client.post(
            f"{APPROVALS}/{approval2_id}/decision",
            headers=write_headers(mgr_csrf, f"app2-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 200
    )
    with postgres.connect() as db:
        db.execute("UPDATE users SET manager_id = %s WHERE id = %s", (new_mgr_id, emp2_id))

    sup_csrf = sign_in(client, passwords, "demo.support")
    start_recheck = client.post(
        f"{TICKETS}/{ticket2_id}/support-actions",
        headers=write_headers(sup_csrf, f"recheck-start-{uuid4()}"),
        json={"action": "start", "revision": 1, "ticket_version": 2},
    )
    assert start_recheck.status_code == 200
    recheck_body = start_recheck.json()
    assert SupportActionResponse.model_validate(recheck_body).model_dump(mode="json") == recheck_body
    assert recheck_body["result_code"] == "reapproval_required"
    assert recheck_body["approval_id"] != str(approval2_id)

    with Session(engine) as db:
        t2 = db.get(Ticket, ticket2_id)
        assert t2.status == "Pending approval"
        assert t2.support_id is None
        assert t2.fulfillment_started_at is None
        assert db.get(Approval, approval2_id).invalidated_at is not None

    # After obsolete support assignment is cleared, the previous Support User cannot replay on it.
    assert (
        client.post(
            f"{TICKETS}/{ticket2_id}/support-actions",
            headers=write_headers(sup_csrf, f"recheck-replay-{uuid4()}"),
            json={"action": "start", "revision": 1, "ticket_version": 2},
        ).status_code
        == 404
    )

    # 3. Authority change AFTER start (In progress) BEFORE complete -> Needs attention, 0 allocations.
    emp3_id, _, _ = create_user_with_role(
        postgres, login_prefix="emp.reroute3", roles=("requester",), manager_id=MANAGER
    )
    ticket3_id, approval3_id = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1, requester_id=emp3_id
    )
    mgr_csrf = sign_in(client, passwords, "demo.manager")
    assert (
        client.post(
            f"{APPROVALS}/{approval3_id}/decision",
            headers=write_headers(mgr_csrf, f"app3-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 200
    )
    sup_csrf = sign_in(client, passwords, "demo.support")
    assert (
        client.post(
            f"{TICKETS}/{ticket3_id}/support-actions",
            headers=write_headers(sup_csrf, f"start3-{uuid4()}"),
            json={"action": "start", "revision": 1, "ticket_version": 2},
        ).status_code
        == 200
    )
    with postgres.connect() as db:
        db.execute("UPDATE users SET manager_id = %s WHERE id = %s", (new_mgr_id, emp3_id))

    complete_recheck = client.post(
        f"{TICKETS}/{ticket3_id}/support-actions",
        headers=write_headers(sup_csrf, f"complete3-{uuid4()}"),
        json={"action": "complete", "revision": 1, "ticket_version": 3},
    )
    assert complete_recheck.status_code == 200
    assert complete_recheck.json()["result_code"] == "needs_attention"

    with Session(engine) as db:
        t3 = db.get(Ticket, ticket3_id)
        assert t3.status == "Needs attention"
        assert t3.fulfillment_started_at is not None
        assert db.get(Approval, approval3_id).invalidated_at is not None
        assert (
            db.scalar(
                select(func.count())
                .select_from(EquipmentAllocation)
                .where(EquipmentAllocation.ticket_id == ticket3_id)
            )
            == 0
        )

    # 4. Equipment item deactivated after approval before start -> Needs attention, never started.
    deact_item, _ = create_item_with_assets(postgres, count=1)
    t4_id, a4_id = create_pending_equipment_ticket(
        engine, postgres, item_id=deact_item, quantity=1
    )
    mgr_csrf = sign_in(client, passwords, "demo.manager")
    assert (
        client.post(
            f"{APPROVALS}/{a4_id}/decision",
            headers=write_headers(mgr_csrf, f"app4-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 200
    )
    with postgres.connect() as db:
        db.execute("UPDATE equipment_items SET active = false WHERE id = %s", (deact_item,))

    sup_csrf = sign_in(client, passwords, "demo.support")
    deact_start = client.post(
        f"{TICKETS}/{t4_id}/support-actions",
        headers=write_headers(sup_csrf, f"deact-start-{uuid4()}"),
        json={"action": "start", "revision": 1, "ticket_version": 2},
    )
    assert deact_start.status_code == 200
    assert deact_start.json()["result_code"] == "needs_attention"
    with Session(engine) as db:
        t4 = db.get(Ticket, t4_id)
        assert t4.status == "Needs attention"
        assert t4.fulfillment_started_at is None


def test_insufficient_inventory_allocates_zero_assets_and_moves_to_needs_attention(
    client, postgres, passwords
):
    engine = client.app.state.database.engine
    item_id, asset_ids = create_item_with_assets(postgres, count=1)
    ticket_id, approval_id = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=2
    )

    mgr_csrf = sign_in(client, passwords, "demo.manager")
    assert (
        client.post(
            f"{APPROVALS}/{approval_id}/decision",
            headers=write_headers(mgr_csrf, f"insuff-app-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 200
    )

    sup_csrf = sign_in(client, passwords, "demo.support")
    assert (
        client.post(
            f"{TICKETS}/{ticket_id}/support-actions",
            headers=write_headers(sup_csrf, f"insuff-start-{uuid4()}"),
            json={"action": "start", "revision": 1, "ticket_version": 2},
        ).status_code
        == 200
    )

    complete_key = f"insuff-complete-{uuid4()}"
    res = client.post(
        f"{TICKETS}/{ticket_id}/support-actions",
        headers=write_headers(sup_csrf, complete_key),
        json={"action": "complete", "revision": 1, "ticket_version": 3},
    )
    assert res.status_code == 200
    body = res.json()
    assert SupportActionResponse.model_validate(body).model_dump(mode="json") == body
    assert body["result_code"] == "needs_attention"

    with Session(engine) as db:
        assert db.get(Ticket, ticket_id).status == "Needs attention"
        assert (
            db.scalar(
                select(func.count())
                .select_from(EquipmentAllocation)
                .where(EquipmentAllocation.asset_id == asset_ids[0])
            )
            == 0
        )
        actions = list(
            db.scalars(
                select(TicketEvent.action)
                .where(TicketEvent.ticket_id == ticket_id)
                .order_by(TicketEvent.occurred_at.asc(), TicketEvent.id.asc())
            )
        )
        assert actions[-2:] == ["fulfillment_attempted", "needs_attention"]

    # Replaying the insufficient-stock completion returns the same needs_attention snapshot.
    replay = client.post(
        f"{TICKETS}/{ticket_id}/support-actions",
        headers=write_headers(sup_csrf, complete_key),
        json={"action": "complete", "revision": 1, "ticket_version": 3},
    )
    assert replay.status_code == 200 and replay.json() == body


def test_concurrent_decisions_same_key_different_keys_and_competing_receipts(client, postgres):
    engine = client.app.state.database.engine
    mgr = Actor(MANAGER, "Demo Manager", frozenset({Role.APPROVER}))
    item_id, _ = create_item_with_assets(postgres, count=3)

    # 1. Concurrent same-key retries produce one commit and identical replays.
    t1, a1 = create_pending_equipment_ticket(engine, postgres, item_id=item_id, quantity=1)
    barrier = Barrier(4)
    same_key = f"conc-dec-same-{uuid4()}"

    def decide_same():
        barrier.wait()
        return record_decision(
            engine,
            mgr,
            approval_id=a1,
            decision="approve",
            revision=1,
            ticket_version=1,
            idempotency_key=same_key,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [f.result() for f in [pool.submit(decide_same) for _ in range(4)]]

    assert all(r.http_status == 200 for r in results)
    assert len({r.snapshot["ticket_version"] for r in results}) == 1
    assert sum(1 for r in results if not r.replayed) == 1
    assert sum(1 for r in results if r.replayed) == 3

    # 2. Concurrent different-key approve vs reject allows only one decision.
    t2, a2 = create_pending_equipment_ticket(engine, postgres, item_id=item_id, quantity=1)
    barrier2 = Barrier(2)

    def decide_diff(decision: str):
        barrier2.wait()
        try:
            res = record_decision(
                engine,
                mgr,
                approval_id=a2,
                decision=decision,
                revision=1,
                ticket_version=1,
                reason="Declined" if decision == "reject" else None,
                idempotency_key=f"conc-dec-diff-{decision}-{uuid4()}",
            )
            return ("ok", res.snapshot["result_code"])
        except Conflict:
            return ("conflict", None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [
            f.result() for f in (pool.submit(decide_diff, "approve"), pool.submit(decide_diff, "reject"))
        ]

    assert sum(1 for kind, _ in outcomes if kind == "ok") == 1
    assert sum(1 for kind, _ in outcomes if kind == "conflict") == 1
    winner_code = next(code for kind, code in outcomes if kind == "ok")
    with Session(engine) as db:
        assert db.get(Approval, a2).decision == winner_code
        assert db.get(Ticket, t2).status == ("Approved" if winner_code == "approved" else "Rejected")

    # 3. Competing receipt insert across two distinct approvals with the same key rolls back loser.
    t3, a3 = create_pending_equipment_ticket(engine, postgres, item_id=item_id, quantity=1)
    t4, a4 = create_pending_equipment_ticket(engine, postgres, item_id=item_id, quantity=1)
    barrier3 = Barrier(2)
    competing_key = f"conc-dec-competing-{uuid4()}"

    def decide_competing(app_id: UUID):
        barrier3.wait()
        try:
            record_decision(
                engine,
                mgr,
                approval_id=app_id,
                decision="approve",
                revision=1,
                ticket_version=1,
                idempotency_key=competing_key,
            )
            return ("ok", app_id)
        except Conflict:
            return ("conflict", app_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        comp_outcomes = [
            f.result() for f in (pool.submit(decide_competing, a3), pool.submit(decide_competing, a4))
        ]

    winners = [aid for kind, aid in comp_outcomes if kind == "ok"]
    losers = [aid for kind, aid in comp_outcomes if kind == "conflict"]
    assert len(winners) == 1 and len(losers) == 1
    loser_ticket = t3 if losers[0] == a3 else t4
    with Session(engine) as db:
        assert db.get(Approval, winners[0]).decision == "approved"
        assert db.get(Approval, losers[0]).decision == "pending"
        assert db.get(Ticket, loser_ticket).status == "Pending approval"
        assert db.get(Ticket, loser_ticket).version == 1


def test_concurrent_tickets_competing_for_one_asset_and_two_assets(client, postgres):
    engine = client.app.state.database.engine
    mgr = Actor(MANAGER, "Demo Manager", frozenset({Role.APPROVER}))
    sup = Actor(SUPPORT, "Demo Support", frozenset({Role.SUPPORT}))

    def prepare_in_progress(item_id: UUID) -> UUID:
        tid, aid = create_pending_equipment_ticket(engine, postgres, item_id=item_id, quantity=1)
        record_decision(
            engine,
            mgr,
            approval_id=aid,
            decision="approve",
            revision=1,
            ticket_version=1,
            idempotency_key=f"prep-app-{uuid4()}",
        )
        execute_equipment_support_action(
            engine,
            sup,
            ticket_id=tid,
            action="start",
            revision=1,
            ticket_version=2,
            idempotency_key=f"prep-start-{uuid4()}",
        )
        return tid

    # 1. Two tickets compete for 1 available asset: exactly one Fulfilled, one Needs attention.
    item_one, assets_one = create_item_with_assets(postgres, count=1)
    t_a = prepare_in_progress(item_one)
    t_b = prepare_in_progress(item_one)
    barrier = Barrier(2)

    def complete_ticket(tid: UUID):
        barrier.wait()
        return execute_equipment_support_action(
            engine,
            sup,
            ticket_id=tid,
            action="complete",
            revision=1,
            ticket_version=3,
            idempotency_key=f"race-complete-{tid}",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        res_a, res_b = [f.result() for f in (pool.submit(complete_ticket, t_a), pool.submit(complete_ticket, t_b))]

    codes = sorted([res_a.snapshot["result_code"], res_b.snapshot["result_code"]])
    assert codes == ["fulfilled", "needs_attention"]

    with Session(engine) as db:
        allocs = list(
            db.scalars(
                select(EquipmentAllocation).where(EquipmentAllocation.item_id == item_one)
            )
        )
        assert len(allocs) == 1
        assert allocs[0].asset_id == assets_one[0]
        winner_id = allocs[0].ticket_id
        loser_id = t_b if winner_id == t_a else t_a
        assert db.get(Ticket, winner_id).status == "Fulfilled"
        assert db.get(Ticket, loser_id).status == "Needs attention"

    # 2. Two tickets share 2 available assets: both succeed with disjoint allocations.
    item_two, assets_two = create_item_with_assets(postgres, count=2)
    t_c = prepare_in_progress(item_two)
    t_d = prepare_in_progress(item_two)
    barrier2 = Barrier(2)

    def complete_two(tid: UUID):
        barrier2.wait()
        return execute_equipment_support_action(
            engine,
            sup,
            ticket_id=tid,
            action="complete",
            revision=1,
            ticket_version=3,
            idempotency_key=f"race-two-{tid}",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        res_c, res_d = [f.result() for f in (pool.submit(complete_two, t_c), pool.submit(complete_two, t_d))]

    assert res_c.snapshot["result_code"] == "fulfilled"
    assert res_d.snapshot["result_code"] == "fulfilled"
    with Session(engine) as db:
        allocs = list(
            db.scalars(
                select(EquipmentAllocation).where(EquipmentAllocation.item_id == item_two)
            )
        )
        assert len(allocs) == 2
        assert sorted(row.asset_id for row in allocs) == assets_two
        assert {row.ticket_id for row in allocs} == {t_c, t_d}


def test_rollback_recovery_for_decision_and_equipment_allocation(client, postgres, monkeypatch):
    engine = client.app.state.database.engine
    mgr = Actor(MANAGER, "Demo Manager", frozenset({Role.APPROVER}))
    sup = Actor(SUPPORT, "Demo Support", frozenset({Role.SUPPORT}))
    item_id, asset_ids = create_item_with_assets(postgres, count=1)
    ticket_id, approval_id = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1
    )

    # 1. Mid-transaction failure during decision rolls back approval, assignment, events, and receipt.
    real_app_receipt = approvals_service.record_receipt

    def fail_decision_receipt(*args, **kwargs):
        raise RuntimeError("Simulated decision receipt failure")

    monkeypatch.setattr(approvals_service, "record_receipt", fail_decision_receipt)
    dec_key = f"rollback-dec-{uuid4()}"
    with pytest.raises(RuntimeError, match="Simulated decision receipt failure"):
        record_decision(
            engine,
            mgr,
            approval_id=approval_id,
            decision="approve",
            revision=1,
            ticket_version=1,
            idempotency_key=dec_key,
        )

    with Session(engine) as db:
        assert db.get(Approval, approval_id).decision == "pending"
        assert db.get(Approval, approval_id).decided_at is None
        assert db.get(Ticket, ticket_id).status == "Pending approval"
        assert db.get(Ticket, ticket_id).support_id is None
        assert db.get(Ticket, ticket_id).version == 1
        assert db.get(CommandReceipt, (str(MANAGER), "approval.record_decision", dec_key)) is None

    monkeypatch.setattr(approvals_service, "record_receipt", real_app_receipt)
    ok_dec = record_decision(
        engine,
        mgr,
        approval_id=approval_id,
        decision="approve",
        revision=1,
        ticket_version=1,
        idempotency_key=dec_key,
    )
    assert ok_dec.http_status == 200 and ok_dec.snapshot["result_code"] == "approved"

    # Start fulfillment cleanly.
    execute_equipment_support_action(
        engine,
        sup,
        ticket_id=ticket_id,
        action="start",
        revision=1,
        ticket_version=2,
        idempotency_key=f"rollback-start-{uuid4()}",
    )

    # 2. Mid-transaction failure after EquipmentAllocation flush rolls back allocation and status.
    real_ful_receipt = fulfillment_service.record_receipt

    def fail_fulfillment_receipt(*args, **kwargs):
        raise RuntimeError("Simulated fulfillment receipt failure")

    monkeypatch.setattr(fulfillment_service, "record_receipt", fail_fulfillment_receipt)
    comp_key = f"rollback-comp-{uuid4()}"
    with pytest.raises(RuntimeError, match="Simulated fulfillment receipt failure"):
        execute_equipment_support_action(
            engine,
            sup,
            ticket_id=ticket_id,
            action="complete",
            revision=1,
            ticket_version=3,
            idempotency_key=comp_key,
        )

    with Session(engine) as db:
        assert db.get(Ticket, ticket_id).status == "In progress"
        assert db.get(Ticket, ticket_id).version == 3
        assert (
            db.scalar(
                select(func.count())
                .select_from(EquipmentAllocation)
                .where(EquipmentAllocation.asset_id == asset_ids[0])
            )
            == 0
        )
        assert db.get(CommandReceipt, (str(SUPPORT), "ticket.support_action", comp_key)) is None

    monkeypatch.setattr(fulfillment_service, "record_receipt", real_ful_receipt)
    ok_comp = execute_equipment_support_action(
        engine,
        sup,
        ticket_id=ticket_id,
        action="complete",
        revision=1,
        ticket_version=3,
        idempotency_key=comp_key,
    )
    assert ok_comp.http_status == 200 and ok_comp.snapshot["result_code"] == "fulfilled"
    with Session(engine) as db:
        assert db.get(Ticket, ticket_id).status == "Fulfilled"
        assert db.get(EquipmentAllocation, asset_ids[0]).ticket_id == ticket_id


def test_seed_asset_end_to_end_smoke(client, postgres, passwords):
    # Verify the seeded HEADSET and ASSET work end-to-end under desk_runtime.
    engine = client.app.state.database.engine
    ticket_id, approval_id = create_pending_equipment_ticket(
        engine, postgres, item_id=HEADSET, quantity=1
    )
    mgr_csrf = sign_in(client, passwords, "demo.manager")
    assert (
        client.post(
            f"{APPROVALS}/{approval_id}/decision",
            headers=write_headers(mgr_csrf, f"seed-app-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 200
    )
    sup_csrf = sign_in(client, passwords, "demo.support")
    assert (
        client.post(
            f"{TICKETS}/{ticket_id}/support-actions",
            headers=write_headers(sup_csrf, f"seed-start-{uuid4()}"),
            json={"action": "start", "revision": 1, "ticket_version": 2},
        ).status_code
        == 200
    )
    done = client.post(
        f"{TICKETS}/{ticket_id}/support-actions",
        headers=write_headers(sup_csrf, f"seed-comp-{uuid4()}"),
        json={"action": "complete", "revision": 1, "ticket_version": 3},
    )
    assert done.status_code == 200
    assert done.json()["result_code"] == "fulfilled"
    with Session(engine) as db:
        alloc = db.get(EquipmentAllocation, ASSET)
        assert alloc is not None and alloc.ticket_id == ticket_id


def test_receipt_replay_denied_on_authority_loss_deactivation_and_reassignment(
    client, postgres, passwords
):
    engine = client.app.state.database.engine
    item_id, _ = create_item_with_assets(postgres, count=3)
    new_mgr_id, _, _ = create_user_with_role(
        postgres, login_prefix="replay.newmgr", roles=("approver",)
    )
    emp_id, _, _ = create_user_with_role(
        postgres, login_prefix="replay.emp", roles=("requester",), manager_id=MANAGER
    )

    # 1. Equipment approval replay denied with 404 after Direct Manager changes.
    t_eq, a_eq = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1, requester_id=emp_id
    )
    t_eq_b, a_eq_b = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1, requester_id=emp_id
    )
    mgr_csrf = sign_in(client, passwords, "demo.manager")
    eq_key = f"replay-eq-{uuid4()}"
    assert (
        client.post(
            f"{APPROVALS}/{a_eq}/decision",
            headers=write_headers(mgr_csrf, eq_key),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 200
    )

    with postgres.connect() as db:
        db.execute("UPDATE users SET manager_id = %s WHERE id = %s", (new_mgr_id, emp_id))

    # Replay on already-decided approval A returns 404 after authority loss.
    assert (
        client.post(
            f"{APPROVALS}/{a_eq}/decision",
            headers=write_headers(mgr_csrf, eq_key),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 404
    )
    # Cross-approval key reuse on B after authority loss returns 404 (not 409) and repairs B.
    assert (
        client.post(
            f"{APPROVALS}/{a_eq_b}/decision",
            headers=write_headers(mgr_csrf, eq_key),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 404
    )
    with Session(engine) as db:
        assert db.get(Approval, a_eq_b).invalidated_at is not None
        rep = db.scalar(
            select(Approval).where(Approval.ticket_id == t_eq_b, Approval.invalidated_at.is_(None))
        )
        assert rep is not None and rep.approver_id == new_mgr_id

    # 2. Access approval replay denied with 404 on app owner change and on app deactivation.
    app_owner_change = uuid4()
    app_deact = uuid4()
    with postgres.connect() as db:
        for aid, prefix in ((app_owner_change, "OwnerChg"), (app_deact, "AppDeact")):
            db.execute(
                "INSERT INTO applications (id, name, active, owner_id) VALUES (%s, %s, true, %s)",
                (aid, f"{prefix}-{aid}", MANAGER),
            )
            db.execute(
                "INSERT INTO access_rules (app_id, level, department) VALUES (%s, 'read_only', 'Operations')",
                (aid,),
            )

    def create_and_approve_access(aid: UUID) -> tuple[UUID, str]:
        cid, tid = uuid4(), uuid4()
        with postgres.connect() as db:
            db.execute("INSERT INTO conversations (id, requester_id) VALUES (%s, %s)", (cid, REQUESTER))
            db.execute(
                "INSERT INTO intake_turns (conversation_id, turn_id, deadline_at) "
                "VALUES (%s, %s, now() + interval '45 seconds')",
                (cid, tid),
            )
        req_actor = Actor(REQUESTER, "Demo Requester", frozenset({Role.REQUESTER}))
        save_draft(
            engine,
            req_actor,
            conversation_id=cid,
            turn_id=tid,
            expected_version=None,
            phase=DraftPhase.READY_TO_SUBMIT,
            validated_fields={
                "category": "access",
                "app_id": str(aid),
                "level": "read_only",
                "justification": "Quarterly review",
            },
        )
        created = confirm_and_create(
            engine,
            req_actor,
            conversation_id=cid,
            draft_version=1,
            idempotency_key=f"acc-conf-{uuid4()}",
            confirmed=True,
        )
        approval_uuid = UUID(created.snapshot["approval_id"])
        key = f"acc-dec-{uuid4()}"
        assert (
            client.post(
                f"{APPROVALS}/{approval_uuid}/decision",
                headers=write_headers(mgr_csrf, key),
                json={"decision": "approve", "revision": 1, "ticket_version": 1},
            ).status_code
            == 200
        )
        return approval_uuid, key

    a_owner, key_owner = create_and_approve_access(app_owner_change)
    a_deact, key_deact = create_and_approve_access(app_deact)

    with postgres.connect() as db:
        db.execute(
            "UPDATE applications SET owner_id = %s WHERE id = %s",
            (new_mgr_id, app_owner_change),
        )
        db.execute("UPDATE applications SET active = false WHERE id = %s", (app_deact,))

    assert (
        client.post(
            f"{APPROVALS}/{a_owner}/decision",
            headers=write_headers(mgr_csrf, key_owner),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"{APPROVALS}/{a_deact}/decision",
            headers=write_headers(mgr_csrf, key_deact),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 404
    )
    assert client.get(f"{APPROVALS}/{a_owner}").status_code == 404
    assert client.get(f"{APPROVALS}/{a_deact}").status_code == 404

    # 3. Approver account deactivation blocks replay and direct service reads.
    t_deact_actor, a_deact_actor = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1
    )
    deact_key = f"deact-mgr-{uuid4()}"
    assert (
        client.post(
            f"{APPROVALS}/{a_deact_actor}/decision",
            headers=write_headers(mgr_csrf, deact_key),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 200
    )
    try:
        with postgres.connect() as db:
            db.execute("UPDATE users SET active = false WHERE id = %s", (MANAGER,))
        assert (
            client.post(
                f"{APPROVALS}/{a_deact_actor}/decision",
                headers=write_headers(mgr_csrf, deact_key),
                json={"decision": "approve", "revision": 1, "ticket_version": 1},
            ).status_code
            == 401
        )
        stale_mgr = Actor(MANAGER, "Demo Manager", frozenset({Role.APPROVER}))
        assert list_assigned_approvals(engine, stale_mgr) == []
        with pytest.raises(Inaccessible):
            get_assigned_approval(engine, stale_mgr, a_deact_actor)
        with pytest.raises(Inaccessible):
            record_decision(
                engine,
                stale_mgr,
                approval_id=a_deact_actor,
                decision="approve",
                revision=1,
                ticket_version=1,
                idempotency_key=deact_key,
            )
    finally:
        with postgres.connect() as db:
            db.execute("UPDATE users SET active = true WHERE id = %s", (MANAGER,))

    # 4. Support reassignment and support deactivation block support-action receipt replay.
    sup_csrf = sign_in(client, passwords, "demo.support")
    start_key = f"reassign-start-{uuid4()}"
    assert (
        client.post(
            f"{TICKETS}/{t_deact_actor}/support-actions",
            headers=write_headers(sup_csrf, start_key),
            json={"action": "start", "revision": 1, "ticket_version": 2},
        ).status_code
        == 200
    )
    other_sup_id, _, _ = create_user_with_role(
        postgres, login_prefix="reassign.sup", roles=("support",)
    )
    try:
        with postgres.connect() as db:
            db.execute(
                "UPDATE tickets SET support_id = %s WHERE id = %s",
                (other_sup_id, t_deact_actor),
            )
        assert (
            client.post(
                f"{TICKETS}/{t_deact_actor}/support-actions",
                headers=write_headers(sup_csrf, start_key),
                json={"action": "start", "revision": 1, "ticket_version": 2},
            ).status_code
            == 404
        )
        with postgres.connect() as db:
            db.execute(
                "UPDATE tickets SET support_id = %s WHERE id = %s",
                (SUPPORT, t_deact_actor),
            )
            db.execute("UPDATE users SET active = false WHERE id = %s", (SUPPORT,))
        assert (
            client.post(
                f"{TICKETS}/{t_deact_actor}/support-actions",
                headers=write_headers(sup_csrf, start_key),
                json={"action": "start", "revision": 1, "ticket_version": 2},
            ).status_code
            == 401
        )
        stale_sup = Actor(SUPPORT, "Demo Support", frozenset({Role.SUPPORT}))
        with pytest.raises(Inaccessible):
            execute_equipment_support_action(
                engine,
                stale_sup,
                ticket_id=t_deact_actor,
                action="start",
                revision=1,
                ticket_version=2,
                idempotency_key=start_key,
            )
    finally:
        with postgres.connect() as db:
            db.execute("UPDATE users SET active = true WHERE id = %s", (SUPPORT,))
            db.execute("UPDATE users SET active = false WHERE id = %s", (other_sup_id,))


def test_approval_detail_reload_dynamic_allowed_actions_and_queue_filtering(
    client, postgres, passwords
):
    engine = client.app.state.database.engine
    item_id, _ = create_item_with_assets(postgres, count=2)
    mgr_csrf = sign_in(client, passwords, "demo.manager")

    # 1. Rejected approval leaves pending queue, reloads with reason and empty allowed_actions.
    _, a_rej = create_pending_equipment_ticket(engine, postgres, item_id=item_id, quantity=1)
    assert any(row["approval_id"] == str(a_rej) for row in client.get(APPROVALS).json())
    assert (
        client.post(
            f"{APPROVALS}/{a_rej}/decision",
            headers=write_headers(mgr_csrf, f"rej-reload-{uuid4()}"),
            json={"decision": "reject", "revision": 1, "ticket_version": 1, "reason": "Budget cap"},
        ).status_code
        == 200
    )
    assert all(row["approval_id"] != str(a_rej) for row in client.get(APPROVALS).json())
    rej_detail = client.get(f"{APPROVALS}/{a_rej}")
    assert rej_detail.status_code == 200
    rej_body = rej_detail.json()
    assert rej_body["decision"] == "rejected"
    assert rej_body["decision_reason"] == "Budget cap"
    assert rej_body["decided_at"] is not None
    assert rej_body["ticket_status"] == "Rejected"
    assert rej_body["allowed_actions"] == []

    # 2. Stale revision approval leaves queue, reloads with current_rev=2 and allowed_actions=[].
    t_stale, a_stale = create_pending_equipment_ticket(engine, postgres, item_id=item_id, quantity=1)
    with postgres.connect() as db:
        db.execute(
            """INSERT INTO revisions (ticket_id, rev, author_id, category, item_id, quantity,
                   justification, priority, policy_version, response_due_at, disposition_due_at)
               VALUES (%s, 2, %s, 'equipment', %s, 2, 'Updated quantity', 'P4', 'v1', now(), now())""",
            (t_stale, REQUESTER, item_id),
        )
        db.execute("UPDATE tickets SET current_rev = 2, version = 2 WHERE id = %s", (t_stale,))
    assert all(row["approval_id"] != str(a_stale) for row in client.get(APPROVALS).json())
    stale_detail = client.get(f"{APPROVALS}/{a_stale}")
    assert stale_detail.status_code == 200
    assert stale_detail.json()["revision"] == 1
    assert stale_detail.json()["current_rev"] == 2
    assert stale_detail.json()["allowed_actions"] == []
    assert (
        client.post(
            f"{APPROVALS}/{a_stale}/decision",
            headers=write_headers(mgr_csrf, f"stale-rev-dec-{uuid4()}"),
            json={"decision": "approve", "revision": 2, "ticket_version": 2},
        ).status_code
        == 409
    )

    # 3. Invalidated approval leaves queue, reloads with invalidated_at and allowed_actions=[].
    _, a_inv = create_pending_equipment_ticket(engine, postgres, item_id=item_id, quantity=1)
    with postgres.connect() as db:
        db.execute("UPDATE approvals SET invalidated_at = now() WHERE id = %s", (a_inv,))
    assert all(row["approval_id"] != str(a_inv) for row in client.get(APPROVALS).json())
    inv_detail = client.get(f"{APPROVALS}/{a_inv}")
    assert inv_detail.status_code == 200
    assert inv_detail.json()["invalidated_at"] is not None
    assert inv_detail.json()["allowed_actions"] == []
    assert (
        client.post(
            f"{APPROVALS}/{a_inv}/decision",
            headers=write_headers(mgr_csrf, f"inv-dec-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 409
    )


def test_stale_support_replacement_no_duplicate_assignment_and_missing_support_safety(
    client, postgres, passwords
):
    engine = client.app.state.database.engine
    item_id, _ = create_item_with_assets(postgres, count=2)
    mgr_csrf = sign_in(client, passwords, "demo.manager")

    # 1. Blocked pending route with stale inactive support_id replaces it with eligible SUPPORT.
    stale_sup_id, _, _ = create_user_with_role(
        postgres, login_prefix="stale.sup", roles=("support",), active=False
    )
    emp1, _, _ = create_user_with_role(
        postgres, login_prefix="suprep.emp1", roles=("requester",), manager_id=MANAGER
    )
    t1, a1 = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1, requester_id=emp1
    )
    with postgres.connect() as db:
        db.execute("UPDATE tickets SET support_id = %s WHERE id = %s", (stale_sup_id, t1))
        db.execute("UPDATE users SET manager_id = NULL WHERE id = %s", (emp1,))

    assert (
        client.post(
            f"{APPROVALS}/{a1}/decision",
            headers=write_headers(mgr_csrf, f"rep-stale-sup-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 404
    )
    with Session(engine) as db:
        ticket1 = db.get(Ticket, t1)
        assert ticket1.status == "Needs attention"
        assert ticket1.support_id == SUPPORT
        actions1 = list(
            db.scalars(
                select(TicketEvent.action)
                .where(TicketEvent.ticket_id == t1)
                .order_by(TicketEvent.occurred_at.asc(), TicketEvent.id.asc())
            )
        )
        assert actions1[-3:] == ["invalidated", "needs_attention", "assigned"]

    # 2. Blocked pending route with already-valid support_id emits no duplicate assigned event.
    emp2, _, _ = create_user_with_role(
        postgres, login_prefix="suprep.emp2", roles=("requester",), manager_id=MANAGER
    )
    t2, a2 = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1, requester_id=emp2
    )
    with postgres.connect() as db:
        db.execute("UPDATE tickets SET support_id = %s WHERE id = %s", (SUPPORT, t2))
        db.execute("UPDATE users SET manager_id = NULL WHERE id = %s", (emp2,))

    assert (
        client.post(
            f"{APPROVALS}/{a2}/decision",
            headers=write_headers(mgr_csrf, f"keep-valid-sup-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 404
    )
    with Session(engine) as db:
        ticket2 = db.get(Ticket, t2)
        assert ticket2.status == "Needs attention"
        assert ticket2.support_id == SUPPORT
        assigned_count = db.scalar(
            select(func.count())
            .select_from(TicketEvent)
            .where(TicketEvent.ticket_id == t2, TicketEvent.action == "assigned")
        )
        assert assigned_count == 0

    # 3. Blocked pending route with NO eligible Support User does not commit unassigned Needs attention.
    emp3, _, _ = create_user_with_role(
        postgres, login_prefix="suprep.emp3", roles=("requester",), manager_id=MANAGER
    )
    t3, a3 = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1, requester_id=emp3
    )
    try:
        with postgres.connect() as db:
            db.execute("UPDATE users SET active = false WHERE id = %s", (SUPPORT,))
            db.execute("UPDATE users SET manager_id = NULL WHERE id = %s", (emp3,))
        assert (
            client.post(
                f"{APPROVALS}/{a3}/decision",
                headers=write_headers(mgr_csrf, f"no-sup-repair-{uuid4()}"),
                json={"decision": "approve", "revision": 1, "ticket_version": 1},
            ).status_code
            == 404
        )
        with Session(engine) as db:
            ticket3 = db.get(Ticket, t3)
            assert ticket3.status == "Pending approval"
            assert ticket3.support_id is None
            assert db.get(Approval, a3).invalidated_at is None
    finally:
        with postgres.connect() as db:
            db.execute("UPDATE users SET active = true WHERE id = %s", (SUPPORT,))


def test_malformed_decision_reasons_and_distinct_allocation_failure_notes(
    client, postgres, passwords
):
    engine = client.app.state.database.engine
    item_id, asset_ids = create_item_with_assets(postgres, count=1)
    ticket_id, approval_id = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1
    )

    mgr_csrf = sign_in(client, passwords, "demo.manager")
    mgr_actor = Actor(MANAGER, "Demo Manager", frozenset({Role.APPROVER}))
    for decision in ("approve", "reject"):
        for bad_reason in ("bad\x00reason", "x" * (MAX_REASON_LENGTH + 1)):
            res = client.post(
                f"{APPROVALS}/{approval_id}/decision",
                headers=write_headers(mgr_csrf, f"bad-reason-{uuid4()}"),
                json={
                    "decision": decision,
                    "revision": 1,
                    "ticket_version": 1,
                    "reason": bad_reason,
                },
            )
            assert res.status_code == 422
            assert res.json() == {"detail": "Invalid request"}
            with pytest.raises(InvalidInput):
                record_decision(
                    engine,
                    mgr_actor,
                    approval_id=approval_id,
                    decision=decision,
                    revision=1,
                    ticket_version=1,
                    reason=bad_reason,
                    idempotency_key=f"svc-bad-reason-{uuid4()}",
                )

    # Approve and start, then inject a prior allocation row to verify distinct non-inventory notes.
    assert (
        client.post(
            f"{APPROVALS}/{approval_id}/decision",
            headers=write_headers(mgr_csrf, f"ok-alloc-conflict-{uuid4()}"),
            json={"decision": "approve", "revision": 1, "ticket_version": 1},
        ).status_code
        == 200
    )
    sup_csrf = sign_in(client, passwords, "demo.support")
    assert (
        client.post(
            f"{TICKETS}/{ticket_id}/support-actions",
            headers=write_headers(sup_csrf, f"start-alloc-conflict-{uuid4()}"),
            json={"action": "start", "revision": 1, "ticket_version": 2},
        ).status_code
        == 200
    )
    with postgres.connect() as db:
        db.execute(
            """INSERT INTO equipment_allocations (asset_id, item_id, requester_id, ticket_id, rev)
               VALUES (%s, %s, %s, %s, 1)""",
            (asset_ids[0], item_id, REQUESTER, ticket_id),
        )
    conflict_res = client.post(
        f"{TICKETS}/{ticket_id}/support-actions",
        headers=write_headers(sup_csrf, f"complete-alloc-conflict-{uuid4()}"),
        json={"action": "complete", "revision": 1, "ticket_version": 3},
    )
    assert conflict_res.status_code == 200
    assert conflict_res.json()["result_code"] == "needs_attention"
    with Session(engine) as db:
        events = list(
            db.scalars(
                select(TicketEvent)
                .where(TicketEvent.ticket_id == ticket_id)
                .order_by(TicketEvent.occurred_at.asc(), TicketEvent.id.asc())
            )
        )
        attempt_event, attention_event = events[-2], events[-1]
        assert attempt_event.action == "fulfillment_attempted"
        assert attention_event.action == "needs_attention"
        assert attempt_event.audit_details["reason"] == "existing_allocation_conflict"
        assert "available_quantity" not in attempt_event.audit_details
        assert "Insufficient inventory" not in (attempt_event.public_note or "")
        assert "Insufficient inventory" not in (attention_event.public_note or "")
        assert "reconciliation" in (attention_event.public_note or "")


def test_concurrent_same_key_and_competing_key_support_actions(client, postgres):
    engine = client.app.state.database.engine
    mgr = Actor(MANAGER, "Demo Manager", frozenset({Role.APPROVER}))
    sup = Actor(SUPPORT, "Demo Support", frozenset({Role.SUPPORT}))
    item_id, _ = create_item_with_assets(postgres, count=4)

    def make_approved() -> UUID:
        tid, aid = create_pending_equipment_ticket(engine, postgres, item_id=item_id, quantity=1)
        record_decision(
            engine,
            mgr,
            approval_id=aid,
            decision="approve",
            revision=1,
            ticket_version=1,
            idempotency_key=f"conc-sup-app-{uuid4()}",
        )
        return tid

    # 1. Concurrent same-key retries of start and complete produce identical replays.
    t1 = make_approved()
    barrier_start = Barrier(4)
    same_start_key = f"conc-start-same-{uuid4()}"

    def run_same_start():
        barrier_start.wait()
        return execute_equipment_support_action(
            engine,
            sup,
            ticket_id=t1,
            action="start",
            revision=1,
            ticket_version=2,
            idempotency_key=same_start_key,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        start_results = [f.result() for f in [pool.submit(run_same_start) for _ in range(4)]]
    assert all(r.http_status == 200 and r.snapshot["result_code"] == "in_progress" for r in start_results)
    assert sum(1 for r in start_results if not r.replayed) == 1
    assert sum(1 for r in start_results if r.replayed) == 3

    barrier_comp = Barrier(4)
    same_comp_key = f"conc-comp-same-{uuid4()}"

    def run_same_complete():
        barrier_comp.wait()
        return execute_equipment_support_action(
            engine,
            sup,
            ticket_id=t1,
            action="complete",
            revision=1,
            ticket_version=3,
            idempotency_key=same_comp_key,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        comp_results = [f.result() for f in [pool.submit(run_same_complete) for _ in range(4)]]
    assert all(r.http_status == 200 and r.snapshot["result_code"] == "fulfilled" for r in comp_results)
    assert sum(1 for r in comp_results if not r.replayed) == 1
    assert sum(1 for r in comp_results if r.replayed) == 3

    # 2. Concurrent different-key start calls on the same ticket allow only one.
    t2 = make_approved()
    barrier_diff = Barrier(4)

    def run_diff_start(index: int):
        barrier_diff.wait()
        try:
            res = execute_equipment_support_action(
                engine,
                sup,
                ticket_id=t2,
                action="start",
                revision=1,
                ticket_version=2,
                idempotency_key=f"conc-start-diff-{index}-{uuid4()}",
            )
            return ("ok", res.snapshot["ticket_version"])
        except Conflict:
            return ("conflict", None)

    with ThreadPoolExecutor(max_workers=4) as pool:
        diff_outcomes = [f.result() for f in [pool.submit(run_diff_start, i) for i in range(4)]]
    assert sum(1 for kind, _ in diff_outcomes if kind == "ok") == 1
    assert sum(1 for kind, _ in diff_outcomes if kind == "conflict") == 3

    # 3. Competing receipt insert across two different tickets with the same key rolls back loser.
    t3, t4 = make_approved(), make_approved()
    for tid in (t3, t4):
        execute_equipment_support_action(
            engine,
            sup,
            ticket_id=tid,
            action="start",
            revision=1,
            ticket_version=2,
            idempotency_key=f"prep-competing-{tid}",
        )
    barrier_cross = Barrier(2)
    shared_sup_key = f"conc-sup-competing-{uuid4()}"

    def run_competing_complete(tid: UUID):
        barrier_cross.wait()
        try:
            res = execute_equipment_support_action(
                engine,
                sup,
                ticket_id=tid,
                action="complete",
                revision=1,
                ticket_version=3,
                idempotency_key=shared_sup_key,
            )
            return ("ok", tid, res.snapshot["result_code"])
        except Conflict:
            return ("conflict", tid, None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        cross_outcomes = [
            f.result()
            for f in (pool.submit(run_competing_complete, t3), pool.submit(run_competing_complete, t4))
        ]
    winners = [tid for kind, tid, _ in cross_outcomes if kind == "ok"]
    losers = [tid for kind, tid, _ in cross_outcomes if kind == "conflict"]
    assert len(winners) == 1 and len(losers) == 1
    with Session(engine) as db:
        assert db.get(Ticket, winners[0]).status == "Fulfilled"
        assert db.get(Ticket, losers[0]).status == "In progress"
        assert (
            db.scalar(
                select(func.count())
                .select_from(EquipmentAllocation)
                .where(EquipmentAllocation.ticket_id == losers[0])
            )
            == 0
        )


def test_origin_and_csrf_rejected_on_decision_and_support_action_endpoints(
    client, postgres, passwords
):
    engine = client.app.state.database.engine
    item_id, _ = create_item_with_assets(postgres, count=1)
    ticket_id, approval_id = create_pending_equipment_ticket(
        engine, postgres, item_id=item_id, quantity=1
    )

    mgr_csrf = sign_in(client, passwords, "demo.manager")
    decision_payload = {"decision": "approve", "revision": 1, "ticket_version": 1}
    for headers in (
        {"X-CSRF-Token": mgr_csrf, "Idempotency-Key": f"bad-orig-{uuid4()}"},
        {
            "Origin": "https://evil.example",
            "X-CSRF-Token": mgr_csrf,
            "Idempotency-Key": f"bad-orig-{uuid4()}",
        },
        {"Origin": ORIGIN, "Idempotency-Key": f"no-csrf-{uuid4()}"},
        {"Origin": ORIGIN, "X-CSRF-Token": "wrong-token", "Idempotency-Key": f"bad-csrf-{uuid4()}"},
    ):
        assert (
            client.post(
                f"{APPROVALS}/{approval_id}/decision",
                headers=headers,
                json=decision_payload,
            ).status_code
            == 403
        )

    assert (
        client.post(
            f"{APPROVALS}/{approval_id}/decision",
            headers=write_headers(mgr_csrf, f"csrf-ok-app-{uuid4()}"),
            json=decision_payload,
        ).status_code
        == 200
    )

    sup_csrf = sign_in(client, passwords, "demo.support")
    support_payload = {"action": "start", "revision": 1, "ticket_version": 2}
    for headers in (
        {"X-CSRF-Token": sup_csrf, "Idempotency-Key": f"bad-orig-{uuid4()}"},
        {
            "Origin": "https://evil.example",
            "X-CSRF-Token": sup_csrf,
            "Idempotency-Key": f"bad-orig-{uuid4()}",
        },
        {"Origin": ORIGIN, "Idempotency-Key": f"no-csrf-{uuid4()}"},
        {"Origin": ORIGIN, "X-CSRF-Token": "wrong-token", "Idempotency-Key": f"bad-csrf-{uuid4()}"},
    ):
        assert (
            client.post(
                f"{TICKETS}/{ticket_id}/support-actions",
                headers=headers,
                json=support_payload,
            ).status_code
            == 403
        )
    with Session(engine) as db:
        assert db.get(Ticket, ticket_id).status == "Approved"
