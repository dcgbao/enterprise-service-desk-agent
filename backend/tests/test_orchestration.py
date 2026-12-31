"""HTTP, pinned LangGraph and disposable PostgresSaver with synthetic model responses."""

import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from uuid import UUID, uuid4

import httpx2
import pytest
from fastapi.testclient import TestClient
from model_fixture import chat, config, intake, native_chat, vector
from postgres_fixture import disposable_postgres
from sqlalchemy.orm import Session

from app.ai import limits, prompts
from app.ai.adapter import ModelAdapter
from app.ai.approval import build_approval_graph
from app.ai.runtime import graph_lock
from app.db.connections import Database
from app.db.demo_password import ACCOUNTS, set_password
from app.db.initialize import initialize
from app.db.models import Approval, IntakeTurn, Ticket
from app.db.seed import HEADSET, MANAGER, REQUESTER, SUPPORT, seed
from app.main import create_app
from app.services import access
from app.services import conversations as store
from app.services.authorization import Actor, Conflict, Role
from app.services.recovery import ApprovalRecovery

ORIGIN = "http://127.0.0.1:3000"
PATH = "/api/conversations"
TEXT = "I need one headset for phone calls"
COMPLETE = intake(item="headset", quantity=1, justification="phone calls")


@pytest.fixture(scope="module")
def postgres():
    with disposable_postgres() as settings:
        initialize(settings)
        seed(settings)
        passwords = {login: secrets.token_urlsafe(24) for login in ACCOUNTS}
        for login, password in passwords.items():
            set_password(settings, login, password)
        yield settings, passwords


@pytest.fixture(autouse=True)
def environment(monkeypatch, postgres):
    monkeypatch.setenv("DATABASE_URL", str(postgres[0].runtime().database_url))
    monkeypatch.setenv("BROWSER_ORIGIN", ORIGIN)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(limits, "_THROTTLE", limits.UserThrottle())

    class Words:
        @staticmethod
        def encode_ordinary(text):
            return text.split()

    monkeypatch.setattr(prompts.tiktoken, "get_encoding", lambda _: Words())


@contextmanager
def browser(*responses, tool_responses=(), tool_requests=None, **overrides):
    answers = iter(responses)
    native = iter(tool_responses)
    requests = []

    def mock(request):
        payload = json.loads(request.content)
        if "/embeddings" in str(request.url):
            return httpx2.Response(200, json=vector())
        if "tools" in payload:
            if tool_requests is not None:
                tool_requests.append(payload)
            reply = next(native, chat(None))
        else:
            requests.append(payload)
            reply = next(answers)
        if callable(reply):
            reply = reply()
        if isinstance(reply, Exception):
            raise reply
        return httpx2.Response(200, json=reply)

    with TestClient(create_app(), base_url=ORIGIN) as client:
        state = client.app.state
        state.intake.model = ModelAdapter(
            state.database.engine, config(**overrides), transport=httpx2.MockTransport(mock)
        )
        yield client, requests


def login(client, postgres, role="requester"):
    name = "demo." + role
    result = client.post(
        "/api/auth/login",
        headers={"Origin": ORIGIN},
        json={"login": name, "password": postgres[1][name]},
    )
    assert result.status_code == 200
    return {"Origin": ORIGIN, "X-CSRF-Token": result.json()["csrf_token"]}


def keyed(headers):
    return {**headers, "Idempotency-Key": str(uuid4())}


def create(client, headers):
    key = keyed(headers)
    response = client.post(PATH, headers=key, json={})
    assert response.status_code == 201
    assert client.post(PATH, headers=key).json() == response.json()
    return response.json()["conversation_id"]


def message(text=TEXT, version=0, phase="collecting", action="text"):
    return {
        "turn_id": str(uuid4()),
        "text": text,
        "draft_version": version,
        "phase": phase,
        "action": action,
    }


def send(client, headers, cid, body, status=200):
    response = client.post(f"{PATH}/{cid}/turns", headers=headers, json=body)
    assert response.status_code == status, response.text
    return response.json()


def checkpoint(client, kind, key):
    state = client.app.state
    graph = (
        state.intake.graph
        if kind == "intake"
        else build_approval_graph(state.database.saver, lambda: None)
    )
    return graph.get_state({"configurable": {"thread_id": f"{kind}/{key}"}})


def confirm(client, headers, cid, version=1):
    return client.post(
        "/api/tickets",
        headers=headers,
        json={
            "conversation_id": cid,
            "draft_version": version,
            "confirmed": True,
            "intent": "submit",
        },
    )


def decision(client, headers, aid, reject=False):
    return client.post(
        f"/api/approvals/{aid}/decision",
        headers=headers,
        json={
            "decision": "reject" if reject else "approve",
            "revision": 1,
            "ticket_version": 1,
            "reason": "Unsupported requirement" if reject else None,
        },
    )


def test_clarification_restart_confirmation_approval_and_one_allocation(postgres):
    first = message("I need a headset")
    with browser(chat(intake(item="headset"))) as (client, requests):
        headers = login(client, postgres)
        cid = create(client, headers)
        exchange = send(client, headers, cid, first)
        assert exchange["draft_version"] == 1 and exchange["missing_fields"] == [
            "quantity",
            "justification",
        ]
        assert checkpoint(client, "intake", cid).next == ("wait",)
        assert send(client, headers, cid, first) == exchange and len(requests) == 1
        send(client, headers, cid, {**first, "text": "changed"}, 409)
        assert confirm(client, keyed(headers), cid).status_code == 409

    with browser(chat(intake(quantity=1, justification="phone calls"))) as (client, requests):
        headers = login(client, postgres)
        assert checkpoint(client, "intake", cid).interrupts
        preview = send(
            client, headers, cid, message("One for phone calls", 1, action="clarification")
        )
        assert preview["phase"] == "ready_to_submit" and preview["draft_version"] == 2
        assert preview["draft"]["item"] == "headset" and preview["draft"]["priority"] == "P4"
        assert "submit" in preview["allowed_actions"]
        assert len(requests) == 1 and first["text"] in requests[0]["messages"][1]["content"]
        assert [m["sequence"] for m in client.get(f"{PATH}/{cid}").json()["messages"]] == [
            1,
            2,
            3,
            4,
        ]
        with postgres[0].connect() as db:
            assert db.execute(
                "SELECT count(*) FROM tickets WHERE conversation_id=%s", (cid,)
            ).fetchone() == (0,)
        key = keyed(headers)
        response = confirm(client, key, cid, 2)
        assert response.status_code == 201
        ticket = response.json()
        aid = ticket["approval_id"]
        assert confirm(client, key, cid, 2).json() == ticket
        assert client.get(f"{PATH}/{cid}").json()["phase"] == "submitted"
        send(client, headers, cid, message("change", 2, "ready_to_submit", "edit"), 409)
        assert checkpoint(client, "approval", aid).next == ("decision_wait",)

    with browser() as (client, requests):
        manager = login(client, postgres, "manager")
        assert checkpoint(client, "approval", aid).interrupts
        assert client.get(f"{PATH}/{cid}").status_code == 404
        key = keyed(manager)
        approved = decision(client, key, aid)
        assert approved.status_code == 200
        assert decision(client, key, aid).json() == approved.json()
        snapshot = checkpoint(client, "approval", aid)
        assert not snapshot.next and snapshot.values["phase"] == "handed_off"
        client.app.state.recovery.reconcile(UUID(aid))
        assert checkpoint(client, "approval", aid).config == snapshot.config
        with Session(client.app.state.database.engine) as db:
            assert db.get(Approval, UUID(aid)).workflow_consumed_at
            item = db.get(Ticket, UUID(ticket["ticket_id"]))
            assert item.status == "Approved" and item.support_id == SUPPORT
        support = login(client, postgres, "support")
        assert client.get(f"{PATH}/{cid}").status_code == 404
        for action, version in [("start", 2), ("complete", 3)]:
            key = keyed(support)
            url = f"/api/tickets/{ticket['ticket_id']}/support-actions"
            payload = {"revision": 1, "ticket_version": version, "action": action}
            result = client.post(url, headers=key, json=payload)
            assert result.status_code == 200
            assert client.post(url, headers=key, json=payload).json() == result.json()
        with postgres[0].connect() as db:
            assert db.execute(
                "SELECT count(*) FROM equipment_allocations WHERE ticket_id=%s",
                (ticket["ticket_id"],),
            ).fetchone() == (1,)
        assert not requests


def test_browser_boundary_and_owner_only_commands(postgres, monkeypatch):
    with browser() as (client, calls):
        assert client.get(PATH).status_code == 401
        owner = login(client, postgres)
        assert client.post(PATH, headers=owner).status_code == 422
        assert (
            client.post(PATH, headers=keyed(owner), json={"requester_id": str(SUPPORT)}).status_code
            == 422
        )
        cid = create(client, owner)
        assert cid in [r["conversation_id"] for r in client.get(PATH).json()]
        assert client.get(f"{PATH}/{cid}?thread_id=anything").status_code == 422
        send(client, {"Origin": ORIGIN}, cid, message(), 403)
        send(client, {**owner, "Origin": "https://invalid.example"}, cid, message(), 403)
        for changes in (
            {"state": {}},
            {"thread_id": cid},
            {"resume": {}},
            {"confirmed": True},
            {"action": "submit"},
            {"text": "\x00"},
            {"text": "x" * 4001},
            {"draft_version": True},
        ):
            send(client, owner, cid, {**message(), **changes}, 422)
        send(client, owner, cid, message(version=1), 409)
        send(client, owner, cid, message(action="clarification"), 409)
        send(
            client,
            owner,
            cid,
            {**message(None, action="resolution_feedback"), "resolved": True},
            409,
        )
        assert not client.get(f"{PATH}/{cid}").json()["messages"]

        def forbidden(*args):
            pytest.fail("Unauthorized checkpoint access")

        monkeypatch.setattr(client.app.state.intake.graph, "get_state", forbidden)
        for role in ("manager", "support"):
            other = login(client, postgres, role)
            assert client.post(PATH, headers=keyed(other)).status_code == 404
            assert client.get(f"{PATH}/{cid}").status_code == 404
            send(client, other, cid, message(), 404)
        with postgres[0].connect() as db:
            db.execute("INSERT INTO user_roles VALUES (%s,'requester')", (SUPPORT,))
        try:
            other = login(client, postgres, "support")
            assert client.get(PATH).json() == []
            assert client.get(f"{PATH}/{cid}").status_code == 404
            send(client, other, cid, message(), 404)
        finally:
            with postgres[0].connect() as db:
                db.execute(
                    "DELETE FROM user_roles WHERE user_id=%s AND role='requester'", (SUPPORT,)
                )
        assert not calls


def test_edit_invalidates_preview_before_dispatch_and_serializes_turns(postgres):
    started, release = Event(), Event()

    def slow():
        started.set()
        assert release.wait(8)
        return chat(intake(quantity=2))

    with browser(chat(COMPLETE), slow) as (client, calls):
        headers = login(client, postgres)
        cid = create(client, headers)
        first = message()
        preview = send(client, headers, cid, first)
        send(client, headers, cid, message("Confirm", 1, "ready_to_submit"), 409)
        edit = message("Make that two", 1, "ready_to_submit", "edit")
        state = client.app.state
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(send, client, headers, cid, edit)
            try:
                assert started.wait(6)
                assert state.database.engine.pool.checkedout() == 0
                current = client.get(f"{PATH}/{cid}").json()
                assert current["phase"] == "collecting" and current["draft_version"] == 2
                assert current["pending_input"]["turn_id"] == edit["turn_id"]
                send(client, headers, cid, edit, 409)
                assert confirm(client, keyed(headers), cid).status_code == 409
            finally:
                release.set()
            edited = future.result()
        assert edited["draft"]["quantity"] == 2 and edited["draft_version"] == 3
        assert send(client, headers, cid, first) == preview
        assert len(calls) == 2
        cancelled = send(client, headers, cid, message(None, 3, "ready_to_submit", "cancel"))
        assert cancelled["phase"] == "closed" and cancelled["allowed_actions"] == []
        send(client, headers, cid, message("try again", 5, "closed"), 409)


def test_slots_and_advisory_lock_released_on_exception(postgres):
    with browser(chat(intake(intent="out_of_scope"))) as (client, calls):
        headers = login(client, postgres)
        cid = create(client, headers)
        db = client.app.state.database
        with pytest.raises(ArithmeticError), graph_lock(db, f"intake/{cid}"):
            send(client, headers, cid, message(), 409)
            with graph_lock(db, f"approval/{uuid4()}"):
                send(client, headers, cid, message(), 429)
                assert not calls
                raise ArithmeticError
        reply = send(client, headers, cid, message("Book a train"))
        assert reply["outcome"] == "out_of_scope" and reply["phase"] == "closed"
        assert not checkpoint(client, "intake", cid).next


def test_clarification_limit_preserves_draft_for_explicit_continuation(postgres):
    with browser(chat(intake(item="headset")), *[chat(intake())] * 3, chat(COMPLETE)) as (
        client,
        calls,
    ):
        headers = login(client, postgres)
        cid = create(client, headers)
        send(client, headers, cid, message("a headset"))
        for version in range(1, 4):
            result = send(client, headers, cid, message("unsure", version))
        assert result["outcome"] == "clarification_limit"
        assert result["missing_fields"] == ["quantity", "justification"]
        assert result["draft"]["item"] == "headset"
        assert not checkpoint(client, "intake", cid).next
        assert send(client, headers, cid, message(version=4))["outcome"] == "preview"
        assert len(calls) == 5


@pytest.mark.parametrize(
    ("responses", "outcome", "count"),
    [
        ([chat(None, refusal="private provider content")], "refusal", 1),
        ([chat({"action": "approve"})] * 2, "invalid_output", 2),
        ([httpx2.ReadTimeout("private provider content")] * 2, "timeout", 2),
    ],
)
def test_model_failure_preserves_facts_and_budgets(postgres, responses, outcome, count, caplog):
    with browser(chat(intake(item="headset")), *responses) as (client, calls):
        headers = login(client, postgres)
        cid = create(client, headers)
        send(client, headers, cid, message("a headset"))
        body = message("deterministic private text", 1)
        reply = send(client, headers, cid, body)
        assert reply["draft"]["item"] == "headset" and reply["outcome"] == outcome
        assert "submit" not in reply["allowed_actions"]
        assert send(client, headers, cid, body) == reply and len(calls) == count + 1
        with Session(client.app.state.database.engine) as db:
            turn = db.get(IntakeTurn, (UUID(cid), UUID(body["turn_id"])))
            assert (turn.provider_attempts, turn.retries_used) == (count, count - 1)
            assert 0 < turn.graph_steps <= 16
        assert "private provider content" not in caplog.text + str(reply)
        assert "deterministic private text" not in caplog.text


def test_step_limit_and_unconfigured_model(postgres):
    with browser(chat(COMPLETE)) as (client, calls):
        headers = login(client, postgres)
        cid = create(client, headers)
        runtime = client.app.state.intake
        runtime.step_limit = 1
        reply = send(client, headers, cid, message())
        assert reply["outcome"] == "step_limit" and reply["draft"]["item"] == "headset"
        assert confirm(client, keyed(headers), cid).status_code == 409
        runtime.step_limit = 16
        runtime.model = ModelAdapter(runtime.database.engine, None)
        assert send(client, headers, cid, message(version=1))["outcome"] == "unconfigured"
        assert len(calls) == 1


@pytest.mark.parametrize(
    ("partial", "expected"),
    [
        ("admitted", "preview"),
        ("dispatched", "interrupted"),
        ("expired", "deadline"),
        ("steps", "step_limit"),
    ],
)
def test_restart_after_input_commit_shares_original_limits(postgres, partial, expected):
    with browser() as (client, _):
        headers = login(client, postgres)
        cid = create(client, headers)
        actor = Actor(REQUESTER, "Requester", frozenset({Role.REQUESTER}))
        command = store.TurnRequest.model_validate(message())
        turn = limits.Turn(actor, UUID(cid), command.turn_id)
        deadline = datetime.now(UTC) + timedelta(seconds=45)
        store.admit(client.app.state.database.engine, turn, command, deadline)
        with postgres[0].connect() as db:
            if partial == "expired":
                db.execute(
                    "UPDATE intake_turns SET deadline_at=now() WHERE conversation_id=%s", (cid,)
                )
            elif partial == "steps":
                db.execute(
                    "UPDATE intake_turns SET graph_steps=16 WHERE conversation_id=%s", (cid,)
                )
            elif partial == "dispatched":
                db.execute(
                    "UPDATE intake_turns SET provider_attempts=1 WHERE conversation_id=%s", (cid,)
                )
    with browser(chat(COMPLETE)) as (client, calls):
        headers = login(client, postgres)
        view = client.get(f"{PATH}/{cid}").json()
        assert view["allowed_actions"] == ["retry"]
        send(client, headers, cid, message(), 409)
        reply = send(client, headers, cid, view["pending_input"])
        assert reply["outcome"] == expected and len(reply["messages"]) == 2
        assert len(calls) == int(partial == "admitted")
        assert client.get(f"{PATH}/{cid}").json()["messages"] == reply["messages"]


def unavailable(*args, **kwargs):
    raise RuntimeError("internal checkpoint sentinel")


def test_checkpoint_failure_after_preview_repaired_by_replay(postgres, monkeypatch, caplog):
    body = message()
    with browser(chat(COMPLETE)) as (client, calls):
        headers = login(client, postgres)
        cid = create(client, headers)
        saver = client.app.state.database.saver
        put = saver.put
        failed = Event()

        def crash(config, checkpoint, *args, **kwargs):
            if checkpoint["channel_values"].get("draft_version") == 1:
                failed.set()
                unavailable()
            return put(config, checkpoint, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(saver, "put", crash)
            reply = send(client, headers, cid, body)
        assert failed.is_set() and reply["outcome"] == "preview"
        assert not checkpoint(client, "intake", cid).interrupts and len(calls) == 1
        assert "internal checkpoint sentinel" not in caplog.text
    with browser() as (client, calls):
        headers = login(client, postgres)
        assert send(client, headers, cid, body) == reply
        assert checkpoint(client, "intake", cid).interrupts and not calls
        assert len(client.get(f"{PATH}/{cid}").json()["messages"]) == 2


def test_rejection_before_first_checkpoint_survives_reporting_change(postgres, monkeypatch, caplog):
    with browser(chat(COMPLETE)) as (client, _):
        headers = login(client, postgres)
        cid = create(client, headers)
        send(client, headers, cid, message())
        key = keyed(headers)
        with monkeypatch.context() as patch:
            patch.setattr(client.app.state.database.saver, "put", unavailable)
            ticket = confirm(client, key, cid).json()
            assert confirm(client, key, cid).json() == ticket
            aid = ticket["approval_id"]
            assert not checkpoint(client, "approval", aid).values
            manager = keyed(login(client, postgres, "manager"))
            rejected = decision(client, manager, aid, True)
            assert rejected.status_code == 200
            assert decision(client, manager, aid, True).json() == rejected.json()
            assert "internal checkpoint sentinel" not in caplog.text + rejected.text
        with Session(client.app.state.database.engine) as db:
            row = db.get(Approval, UUID(aid))
            assert row.decision == "rejected" and row.workflow_consumed_at is None
    with postgres[0].connect() as db:
        db.execute("UPDATE users SET manager_id=NULL WHERE id=%s", (REQUESTER,))
    try:
        with Database(postgres[0].runtime()) as database:
            recovery = ApprovalRecovery(database)
            recovery.scan()
            config = {"configurable": {"thread_id": f"approval/{aid}"}}
            graph = build_approval_graph(database.saver, unavailable)
            snapshot = graph.get_state(config)
            assert snapshot.values["phase"] == "rejected" and not snapshot.next
            recovery.reconcile(UUID(aid))
            assert graph.get_state(config).config == snapshot.config
            with Session(database.engine) as db:
                assert db.get(Approval, UUID(aid)).workflow_consumed_at
                assert db.get(Ticket, UUID(ticket["ticket_id"])).status == "Rejected"
    finally:
        with postgres[0].connect() as db:
            db.execute("UPDATE users SET manager_id=%s WHERE id=%s", (MANAGER, REQUESTER))


def test_checkpoint_mismatch_contention_and_consumption_recovery(postgres, monkeypatch):
    from app.services import recovery

    with browser(chat(COMPLETE)) as (client, _):
        state = client.app.state
        headers = login(client, postgres)
        cid = create(client, headers)
        send(client, headers, cid, message())
        with monkeypatch.context() as patch:
            patch.setattr(state.database.saver, "put", unavailable)
            ticket = confirm(client, keyed(headers), cid).json()
        aid = UUID(ticket["approval_id"])
        state.recovery.scan()
        saved = checkpoint(client, "approval", aid)
        assert saved.interrupts
        graph = build_approval_graph(state.database.saver, unavailable)
        config = {"configurable": {"thread_id": f"approval/{aid}"}}
        graph.invoke({**saved.values, "revision": 99}, config, durability="sync")
        state.recovery.reconcile(aid)
        assert checkpoint(client, "approval", aid).values == saved.values
        manager = keyed(login(client, postgres, "manager"))
        with graph_lock(state.database, f"approval/{aid}"):
            approved = decision(client, manager, aid)
            assert approved.status_code == 200
            assert decision(client, manager, aid).json() == approved.json()
            assert checkpoint(client, "approval", aid).interrupts
        load = recovery._load

        def crash(*args, **kwargs):
            if kwargs.get("consume"):
                unavailable()
            return load(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(recovery, "_load", crash)
            assert decision(client, manager, aid).json() == approved.json()
        snapshot = checkpoint(client, "approval", aid)
        assert snapshot.values["phase"] == "handed_off"
        with Session(state.database.engine) as db:
            assert db.get(Approval, aid).workflow_consumed_at is None
    with Database(postgres[0].runtime()) as database:
        ApprovalRecovery(database).reconcile(aid)
        assert (
            build_approval_graph(database.saver, unavailable).get_state(config).config
            == snapshot.config
        )
        with Session(database.engine) as db:
            assert db.get(Approval, aid).workflow_consumed_at is not None


@pytest.mark.parametrize("approved", [False, True])
def test_recovery_replaces_stale_pre_start_authority_once(postgres, approved):
    with browser(chat(COMPLETE)) as (client, _):
        headers = login(client, postgres)
        cid = create(client, headers)
        send(client, headers, cid, message())
        ticket = confirm(client, keyed(headers), cid).json()
        aid = UUID(ticket["approval_id"])
        old = checkpoint(client, "approval", aid)
        state = client.app.state
        if approved:
            with graph_lock(state.database, f"approval/{aid}"):
                manager = keyed(login(client, postgres, "manager"))
                assert decision(client, manager, aid).status_code == 200
        with postgres[0].connect() as db:
            db.execute("INSERT INTO user_roles VALUES (%s,'approver')", (SUPPORT,))
            db.execute("UPDATE users SET manager_id=%s WHERE id=%s", (SUPPORT, REQUESTER))
        try:
            state.recovery.handoff(aid, uuid4())
            state.recovery.handoff(aid, uuid4())
            assert checkpoint(client, "approval", aid).config == old.config
            with postgres[0].connect() as db:
                rows = db.execute(
                    "SELECT id,approver_id,rev FROM approvals WHERE ticket_id=%s AND invalidated_at IS NULL",
                    (ticket["ticket_id"],),
                ).fetchall()
                replacement = rows[0][0]
                assert replacement != aid and rows == [(replacement, SUPPORT, 1)]
                assert db.execute(
                    "SELECT status,version,support_id FROM tickets WHERE id=%s",
                    (ticket["ticket_id"],),
                ).fetchone() == ("Pending approval", 2 + int(approved), None)
                db.execute("UPDATE users SET manager_id=NULL WHERE id=%s", (REQUESTER,))
            assert checkpoint(client, "approval", replacement).interrupts
            state.recovery.handoff(replacement, uuid4())
            with Session(state.database.engine) as db:
                row = db.get(Ticket, UUID(ticket["ticket_id"]))
                assert row.status == "Needs attention" and row.support_id == SUPPORT
                assert db.get(Approval, replacement).invalidated_at is not None
        finally:
            with postgres[0].connect() as db:
                db.execute("UPDATE users SET manager_id=%s WHERE id=%s", (MANAGER, REQUESTER))
                db.execute(
                    "DELETE FROM user_roles WHERE user_id=%s AND role='approver'", (SUPPORT,)
                )


def test_access_preview_and_decision_fulfill_grant(postgres):
    app_id = uuid4()
    with postgres[0].connect() as db:
        db.execute(
            "INSERT INTO applications (id,name,active,owner_id) VALUES (%s,'Workboard',true,%s)",
            (app_id, MANAGER),
        )
        db.execute(
            "INSERT INTO access_rules (app_id,level,department) VALUES (%s,'edit','Operations')",
            (app_id,),
        )
    access = intake(
        intent="application_access", application_name="Workboard", justification="planning"
    )
    with browser(chat(access), chat(intake(intent="application_access", level="edit"))) as (
        client,
        _,
    ):
        headers = login(client, postgres)
        cid = create(client, headers)
        first = send(client, headers, cid, message("Workboard access for planning"))
        assert first["missing_fields"] == ["level"]
        reply = send(client, headers, cid, message("edit", 1))
        assert reply["outcome"] == "preview" and reply["draft"]["level"] == "edit"
        aid = confirm(client, keyed(headers), cid, 2).json()["approval_id"]
        manager = keyed(login(client, postgres, "manager"))
        assert decision(client, manager, aid).status_code == 200
        assert checkpoint(client, "approval", aid).values["phase"] == "access_fulfilled"
        with postgres[0].connect() as db:
            assert db.execute(
                "SELECT count(*) FROM access_grants WHERE app_id=%s", (app_id,)
            ).fetchone() == (1,)
            assert db.execute(
                "SELECT workflow_consumed_at IS NOT NULL FROM approvals WHERE id=%s", (aid,)
            ).fetchone() == (True,)


def test_invalid_edit_and_supported_priority_across_turns(postgres):
    impact = "for our team"
    urgent = "Completely blocked"
    with browser(
        chat({**COMPLETE, "reported_impact": "team", "priority_evidence": impact}),
        chat(intake(reported_urgency="blocked", priority_evidence=urgent)),
        chat(intake(quantity=8)),
    ) as (client, calls):
        headers = login(client, postgres)
        cid = create(client, headers)
        first = message(f"{TEXT} {impact}")
        assert send(client, headers, cid, first)["missing_fields"] == ["reported_urgency"]
        second = message(urgent, 1)
        reply = send(client, headers, cid, second)
        assert reply["draft"]["priority"] == "P2"
        assert reply["draft"]["priority_evidence"] == impact + "\n" + urgent
        assert "_sources" not in reply["draft"]
        fields = checkpoint(client, "intake", cid).values["fields"]
        assert fields["_sources"]["reported_impact"][0] == first["turn_id"]
        assert fields["_sources"]["reported_urgency"][0] == second["turn_id"]
        invalid = send(client, headers, cid, message("I need 8", 2, "ready_to_submit", "edit"))
        assert invalid["phase"] == "collecting" and invalid["missing_fields"] == ["quantity"]
        assert invalid["draft"]["quantity"] is None and len(calls) == 3


def test_software_abstains_without_a_valid_native_search(postgres):
    response = intake(intent="software_support", product="VPN", symptom="fails")
    with browser(chat(response)) as (client, calls):
        headers = login(client, postgres)
        cid = create(client, headers)
        reply = send(client, headers, cid, message("VPN fails"))
        assert reply["draft"]["symptoms"] == "fails" and reply["outcome"] == "escalation_offer"
        assert reply["phase"] == "ready_to_escalate" and len(calls) == 1
        assert reply["messages"][-1]["citations"] == []
        assert checkpoint(client, "intake", cid).next == ("wait",)


def test_unsafe_tracing_blocks_intake_and_releases_lock(postgres, monkeypatch):
    with browser(chat(COMPLETE)) as (client, calls):
        headers = login(client, postgres)
        cid = create(client, headers)
        body = message()
        with monkeypatch.context() as patch:
            patch.setattr("app.ai.runtime.get_debug", lambda: True)
            send(client, headers, cid, body, 503)
            assert not calls
        assert send(client, headers, cid, body)["outcome"] == "preview"


def test_first_checkpoint_outage_returns_saved_response(postgres, monkeypatch):
    with browser(chat(COMPLETE)) as (client, calls):
        headers = login(client, postgres)
        cid = create(client, headers)
        body = message()
        with monkeypatch.context() as patch:
            patch.setattr(client.app.state.database.saver, "get_tuple", unavailable)
            saved = send(client, headers, cid, body)
        assert saved["outcome"] == "interrupted" and "submit" not in saved["allowed_actions"]
        assert send(client, headers, cid, body) == saved and not calls
        assert send(client, headers, cid, message(version=1))["outcome"] == "preview"


def add_headset(postgres):
    # The module shares its database and earlier cases can allocate seed inventory.
    with postgres[0].connect() as db:
        db.execute(
            "INSERT INTO assets (asset_tag, item_id) VALUES (%s, %s)",
            (f"REVIEW-{uuid4()}", HEADSET),
        )


def test_ticket_read_projections_link_and_public_timeline_after_restart(postgres):
    add_headset(postgres)
    with browser(chat(COMPLETE)) as (client, _):
        requester = login(client, postgres)
        cid = create(client, requester)
        assert send(client, requester, cid, message())["ticket_id"] is None
        result = confirm(client, keyed(requester), cid).json()
        tid, aid = result["ticket_id"], result["approval_id"]

    url = f"/api/tickets/{tid}"
    with browser() as (client, calls):
        assert client.get(url).status_code == 401
        requester = login(client, postgres)
        conversation = client.get(f"{PATH}/{cid}").json()
        assert (conversation["phase"], conversation["ticket_id"]) == ("submitted", tid)
        own = client.get("/api/tickets", params={"view": "requester"}).json()
        (summary,) = [ticket for ticket in own if ticket["ticket_id"] == tid]
        assert (summary["status"], summary["revision"], summary["ticket_version"]) == (
            "Pending approval",
            1,
            1,
        )
        assert summary["priority"] == "P4"
        assert summary["response_due_at"] and summary["disposition_due_at"]
        assert client.get("/api/tickets", params={"view": "support"}).json() == []
        assert client.get("/api/tickets", params={"view": "all"}).status_code == 422
        assert client.get(url, params={"view": "approval"}).status_code == 404
        assert client.get(url, params={"view": "support"}).status_code == 404

        login(client, postgres, "support")
        assert client.get(url).status_code == 404
        assert client.get(f"/api/tickets/{uuid4()}").json() == client.get(url).json()
        with postgres[0].connect() as db:
            db.execute("INSERT INTO user_roles VALUES (%s,'requester')", (SUPPORT,))
        try:
            assert client.get("/api/tickets").json() == []
            assert client.get(url, params={"view": "requester"}).status_code == 404
        finally:
            with postgres[0].connect() as db:
                db.execute(
                    "DELETE FROM user_roles WHERE user_id=%s AND role='requester'", (SUPPORT,)
                )
        manager = login(client, postgres, "manager")
        projected = client.get(url)
        assert projected.status_code == 200
        assert client.get(url, params={"view": "requester"}).status_code == 404
        assert projected.json() == client.get(f"/api/approvals/{aid}").json()
        assert projected.json()["allowed_actions"] == ["approve", "reject"]
        assert (
            not {"timeline", "allocated_asset_tags", "conversation_id", "audit_details"}
            & projected.json().keys()
        )
        assert client.get("/api/tickets").json() == []
        with postgres[0].connect() as db:
            db.execute("UPDATE users SET manager_id=NULL WHERE id=%s", (REQUESTER,))
        try:
            assert client.get(url, params={"view": "approval"}).status_code == 404
        finally:
            with postgres[0].connect() as db:
                db.execute("UPDATE users SET manager_id=%s WHERE id=%s", (MANAGER, REQUESTER))

        assert decision(client, keyed(manager), aid).status_code == 200
        support = login(client, postgres, "support")
        queue = client.get("/api/tickets", params={"view": "support"}).json()
        assert next(t for t in queue if t["ticket_id"] == tid)["allowed_actions"] == ["start"]
        assert client.get("/api/tickets").json() == []
        assert client.get(f"{PATH}/{cid}").status_code == 404
        for action, version, next_actions in [("start", 2, ["complete"]), ("complete", 3, [])]:
            response = client.post(
                f"{url}/support-actions",
                headers=keyed(support),
                json={"action": action, "revision": 1, "ticket_version": version},
            )
            assert response.status_code == 200
            assert client.get(url).json()["allowed_actions"] == next_actions
        with postgres[0].connect() as db:
            db.execute(
                "UPDATE ticket_events SET audit_details = %s WHERE ticket_id = %s",
                ('{"private": "audit-only sentinel"}', tid),
            )
            (asset_tag,) = db.execute(
                "SELECT asset_tag FROM assets JOIN equipment_allocations ON assets.id = asset_id WHERE ticket_id = %s",
                (tid,),
            ).fetchone()
        support_view = client.get(url, params={"view": "support"}).json()
        assert support_view["status"] == "Fulfilled"
        assert support_view["allocated_asset_tags"] == [asset_tag]
        with postgres[0].connect() as db:
            db.execute("DELETE FROM user_roles WHERE user_id=%s AND role='support'", (SUPPORT,))
        try:
            assert client.get(url).status_code == 404
            assert client.get("/api/tickets", params={"view": "support"}).json() == []
        finally:
            with postgres[0].connect() as db:
                db.execute("INSERT INTO user_roles VALUES (%s,'support')", (SUPPORT,))

        login(client, postgres)
        own_response = client.get(url)
        assert "audit-only sentinel" not in own_response.text
        own_detail = own_response.json()
        assert own_detail["status"] == "Fulfilled"
        assert own_detail["allocated_asset_tags"] == [asset_tag]
        timeline = own_detail["timeline"]
        assert all(
            set(event)
            == {"occurred_at", "revision", "action", "from_status", "to_status", "public_note"}
            for event in timeline
        )
        assert [event["occurred_at"] for event in timeline] == sorted(
            event["occurred_at"] for event in timeline
        )
        assert {"created", "approved", "started", "fulfilled"} <= {
            event["action"] for event in timeline
        }
        assert not calls


def test_rejection_reason_is_public_and_invalidated_approval_is_hidden(postgres):
    with browser(chat(COMPLETE)) as (client, _):
        requester = login(client, postgres)
        cid = create(client, requester)
        send(client, requester, cid, message())
        ticket = confirm(client, keyed(requester), cid).json()
        tid, aid = ticket["ticket_id"], ticket["approval_id"]
        url = f"/api/tickets/{tid}"
        manager = login(client, postgres, "manager")
        assert decision(client, keyed(manager), aid, reject=True).status_code == 200
        with postgres[0].connect() as db:
            db.execute("UPDATE approvals SET invalidated_at=now() WHERE id=%s", (aid,))
        assert client.get(url).status_code == 404
        login(client, postgres)
        detail = client.get(url).json()
        assert detail["status"] == "Rejected"
        assert detail["allowed_actions"] == []
        assert "Unsupported requirement" in [event["public_note"] for event in detail["timeline"]]


@pytest.mark.parametrize("complete", [False, True])
def test_deferred_equipment_handoff_is_consumed_after_start_and_authority_changes(
    postgres, complete
):
    if complete:
        add_headset(postgres)
    with browser(chat(COMPLETE)) as (client, _):
        requester = login(client, postgres)
        cid = create(client, requester)
        send(client, requester, cid, message())
        ticket = confirm(client, keyed(requester), cid).json()
        tid, aid = ticket["ticket_id"], UUID(ticket["approval_id"])
        state = client.app.state
        with graph_lock(state.database, f"approval/{aid}"):
            manager = login(client, postgres, "manager")
            assert decision(client, keyed(manager), aid).status_code == 200
            support = login(client, postgres, "support")
            for action, version in [("start", 2), ("complete", 3)] if complete else [("start", 2)]:
                reply = client.post(
                    f"/api/tickets/{tid}/support-actions",
                    headers=keyed(support),
                    json={"action": action, "revision": 1, "ticket_version": version},
                )
                assert reply.status_code == 200
                assert reply.json()["result_code"] == (
                    "fulfilled" if action == "complete" else "in_progress"
                )
        assert checkpoint(client, "approval", aid).interrupts
        with Session(state.database.engine) as db:
            assert db.get(Approval, aid).workflow_consumed_at is None
            assert db.get(Ticket, UUID(tid)).fulfillment_started_at is not None
        with postgres[0].connect() as db:
            db.execute("UPDATE users SET manager_id=NULL, active=false WHERE id=%s", (REQUESTER,))
            db.execute("UPDATE users SET active=false WHERE id=%s", (MANAGER,))
            db.execute("DELETE FROM user_roles WHERE user_id=%s AND role='support'", (SUPPORT,))
            db.execute(
                "UPDATE equipment_items SET active=false WHERE id=(SELECT item_id FROM revisions WHERE ticket_id=%s AND rev=1)",
                (tid,),
            )
            db.execute("UPDATE tickets SET support_id=NULL WHERE id=%s", (tid,))
        try:
            with Database(postgres[0].runtime()) as database:
                recovery = ApprovalRecovery(database)
                recovery.reconcile(aid)
                recovery.reconcile(aid)
                with Session(database.engine) as db:
                    assert db.get(Approval, aid).workflow_consumed_at
                    assert db.get(Ticket, UUID(tid)).status == (
                        "Fulfilled" if complete else "In progress"
                    )
            snapshot = checkpoint(client, "approval", aid)
            assert snapshot.values["phase"] == "handed_off" and not snapshot.next
            with postgres[0].connect() as db:
                assert db.execute(
                    "SELECT count(*) FROM approvals WHERE ticket_id=%s", (tid,)
                ).fetchone() == (1,)
                assert db.execute(
                    "SELECT count(*) FROM equipment_allocations WHERE ticket_id=%s", (tid,)
                ).fetchone() == (int(complete),)
        finally:
            with postgres[0].connect() as db:
                db.execute(
                    "UPDATE users SET manager_id=%s, active=true WHERE id=%s", (MANAGER, REQUESTER)
                )
                db.execute("UPDATE users SET active=true WHERE id=%s", (MANAGER,))
                db.execute("INSERT INTO user_roles VALUES (%s,'support')", (SUPPORT,))
                db.execute(
                    "UPDATE equipment_items SET active=true WHERE id=(SELECT item_id FROM revisions WHERE ticket_id=%s AND rev=1)",
                    (tid,),
                )
                db.execute("UPDATE tickets SET support_id=%s WHERE id=%s", (SUPPORT, tid))


def test_dropped_lock_connection_allows_reacquisition(postgres, monkeypatch):
    with Database(postgres[0].runtime()) as database:
        connect = database._connect
        sessions = []

        def track_connection():
            connection = connect()
            sessions.append(connection)
            return connection

        monkeypatch.setattr(database, "_connect", track_connection)
        thread = f"intake/{uuid4()}"
        with graph_lock(database, thread):
            sessions[-1].close()
        with graph_lock(database, thread):
            assert not sessions[-1].closed
        assert len(sessions) == 2
        assert all(connection.closed for connection in sessions)


@pytest.fixture(scope="module")
def software_chunk(postgres):
    chunk_id = uuid4()
    with postgres[0].connect() as db:
        (document_id,) = db.execute(
            "INSERT INTO kb_documents (slug,version,title,audience,active,content_hash,embedding_model) "
            "VALUES ('vpn-orchestration',1,'VPN','employees',true,'fixture','text-embedding-3-small') RETURNING id"
        ).fetchone()
        db.execute(
            "INSERT INTO kb_chunks (id,document_id,ordinal,section,text,embedding) "
            "VALUES (%s,%s,0,'VPN','Private test passage',%s::vector)",
            (chunk_id, document_id, json.dumps([0.1] * 1536)),
        )
    return str(chunk_id)


def test_native_search_persists_evidence_without_grounded_answer(postgres, software_chunk):
    chunk_id = software_chunk
    result = chat(intake(intent="software_support", product="VPN", symptom="fails"))
    empty_grounding = chat({"steps": []})
    tool_requests = []
    with browser(
        result,
        empty_grounding,
        tool_responses=[native_chat("search_policy", {"query": "VPN fails"}), chat(None)],
        tool_requests=tool_requests,
    ) as (client, calls):
        headers = login(client, postgres)
        cid = create(client, headers)
        body = message("VPN fails")
        view = send(client, headers, cid, body)
        assert view["outcome"] == "escalation_offer" and view["phase"] == "ready_to_escalate"
        assert view["messages"][-1]["citations"] == []
        assert "Private test passage" not in json.dumps(view)
        assert checkpoint(client, "intake", cid).values["evidence_ids"] == [str(chunk_id)]
        assert send(client, headers, cid, body) == view
        assert len(tool_requests) == 2 and len(calls) == 2
        selected = tool_requests[0]
        assert [tool["function"]["name"] for tool in selected["tools"]] == ["search_policy"]
        assert selected["tool_choice"]["function"]["name"] == "search_policy"
        with postgres[0].connect() as db:
            assert db.execute(
                "SELECT evidence_refs FROM intake_drafts WHERE conversation_id=%s", (cid,)
            ).fetchone()[0] == [str(chunk_id)]
            assert db.execute(
                "SELECT provider_attempts, retries_used, graph_steps FROM intake_turns WHERE conversation_id=%s",
                (cid,),
            ).fetchone() == (5, 0, 7)
            assert db.execute(
                "SELECT count(*) FROM tickets WHERE conversation_id=%s", (cid,)
            ).fetchone() == (0,)


def test_native_plan_cannot_confirm_equipment(postgres):
    tools = []
    with browser(
        chat(COMPLETE),
        tool_responses=[
            native_chat("draft_action_plan", {"purpose": "submit", "evidence_ids": []})
        ],
        tool_requests=tools,
    ) as (client, _):
        headers = login(client, postgres)
        cid = create(client, headers)
        preview = send(client, headers, cid, message())
        assert preview["outcome"] == "preview" and preview["allowed_actions"] == [
            "submit",
            "edit",
            "cancel",
        ]
        assert {tool["function"]["name"] for tool in tools[0]["tools"]} == {
            "find_related_tickets",
            "draft_action_plan",
        }
        with postgres[0].connect() as db:
            assert db.execute(
                "SELECT count(*) FROM tickets WHERE conversation_id=%s", (cid,)
            ).fetchone() == (0,)
        assert confirm(client, keyed(headers), cid).status_code == 201


def evidence_refs(postgres, cid):
    with postgres[0].connect() as db:
        return db.execute(
            "SELECT evidence_refs FROM intake_drafts WHERE conversation_id=%s ORDER BY version",
            (cid,),
        ).fetchall()


@pytest.mark.parametrize("interruption", ["step_limit", "deadline"])
def test_changed_category_fallback_drops_evidence_and_restarts_clean(
    postgres,
    software_chunk,
    monkeypatch,
    interruption,
):
    tools = []
    grounded = chat(
        {
            "steps": [
                {
                    "instruction": "Reconnect the VPN client.",
                    "citations": [{"chunk_id": software_chunk, "span": "Private test passage"}],
                }
            ]
        }
    )
    with browser(
        chat(intake(intent="software_support", product="VPN", symptom="fails")),
        grounded,
        chat(COMPLETE),
        tool_responses=[native_chat("search_policy", {"query": "VPN fails"})],
        tool_requests=tools,
    ) as (client, _):
        headers = login(client, postgres)
        cid = create(client, headers)
        assert send(client, headers, cid, message("VPN fails"))["outcome"] == "guidance"
        runtime = client.app.state.intake
        if interruption == "step_limit":
            runtime.step_limit = 2
        else:
            extract = runtime.model.extract

            def expire_after_classification(turn, *args, **kwargs):
                result = extract(turn, *args, **kwargs)
                assert result.outcome == "success"
                with postgres[0].connect() as db:
                    db.execute(
                        "UPDATE intake_turns SET deadline_at=now() WHERE turn_id=%s",
                        (turn.turn_id,),
                    )
                return result

            monkeypatch.setattr(runtime.model, "extract", expire_after_classification)
        body = message(version=1)
        fallback = send(client, headers, cid, body)
        assert fallback["outcome"] == interruption
        assert fallback["draft"]["category"] == "equipment"
        assert evidence_refs(postgres, cid) == [([software_chunk],), ([],)]
        assert len(tools) == 1

    with browser(chat(COMPLETE)) as (client, calls):
        headers = login(client, postgres)
        assert send(client, headers, cid, body) == fallback and not calls
        preview = send(client, headers, cid, message(version=2))
        assert preview["outcome"] == "preview"
        assert checkpoint(client, "intake", cid).values["evidence_ids"] == []
        assert evidence_refs(postgres, cid)[-1] == ([],)


@pytest.mark.parametrize(
    ("text", "extracted", "compatible"),
    [
        ("DNS client fails", {"product": "DNS client"}, False),
        ("It now freezes", {"symptom": "freezes"}, False),
        ("macOS", {"environment": "macOS"}, False),
        (
            "I cannot work",
            {"reported_urgency": "blocked", "priority_evidence": "I cannot work"},
            True,
        ),
    ],
)
def test_software_evidence_compatibility_when_no_replacement(
    postgres, software_chunk, text, extracted, compatible
):
    grounded = chat(
        {
            "steps": [
                {
                    "instruction": "Reconnect the VPN client.",
                    "citations": [{"chunk_id": software_chunk, "span": "Private test passage"}],
                }
            ]
        }
    )
    with browser(
        chat(intake(intent="software_support", product="VPN", symptom="fails")),
        grounded,
        chat(intake(intent="software_support", **extracted)),
        tool_responses=[
            native_chat("search_policy", {"query": "VPN fails"}),
            httpx2.ReadTimeout("fixture timeout"),
        ],
        provider_retries=0,
    ) as (client, _):
        headers = login(client, postgres)
        cid = create(client, headers)
        send(client, headers, cid, message("VPN fails"))
        send(client, headers, cid, message(text, 1))
        expected = [software_chunk] if compatible else []
        assert evidence_refs(postgres, cid) == [([software_chunk],), (expected,)]
        assert checkpoint(client, "intake", cid).values["evidence_ids"] == expected


@pytest.mark.parametrize("closing", ["cancel", "out_of_scope"])
def test_closed_draft_drops_evidence(postgres, software_chunk, closing):
    grounded = chat(
        {
            "steps": [
                {
                    "instruction": "Reconnect the VPN client.",
                    "citations": [{"chunk_id": software_chunk, "span": "Private test passage"}],
                }
            ]
        }
    )
    with browser(
        chat(intake(intent="software_support", product="VPN", symptom="fails")),
        grounded,
        chat(intake(intent="out_of_scope")),
        tool_responses=[native_chat("search_policy", {"query": "VPN fails"})],
    ) as (client, _):
        headers = login(client, postgres)
        cid = create(client, headers)
        send(client, headers, cid, message("VPN fails"))
        close = (
            message(None, 1, action="cancel")
            if closing == "cancel"
            else message("Reserve a restaurant", 1)
        )
        assert send(client, headers, cid, close)["phase"] == "closed"
        assert evidence_refs(postgres, cid) == [([software_chunk],), ([],)]


def test_unresolved_intent_and_resume_do_not_reuse_stale_tool_data(postgres, software_chunk):
    tools = []
    grounded = chat(
        {
            "steps": [
                {
                    "instruction": "Reconnect the VPN client.",
                    "citations": [{"chunk_id": software_chunk, "span": "Private test passage"}],
                }
            ]
        }
    )
    with browser(
        chat(intake(intent="software_support", product="VPN", symptom="fails")),
        grounded,
        chat(intake(intent="unclear")),
        tool_responses=[native_chat("search_policy", {"query": "VPN fails"})],
        tool_requests=tools,
    ) as (client, _):
        headers = login(client, postgres)
        cid = create(client, headers)
        send(client, headers, cid, message("VPN fails"))
        ambiguous = message("I need something different", 1)
        original = send(client, headers, cid, ambiguous)
        assert original["missing_fields"][0] == "intent"
        assert (
            original["messages"][-1]["text"]
            == "Do you need equipment, software help, or application access?"
        )
        assert len(tools) == 1
        with postgres[0].connect() as db:
            assert db.execute(
                "SELECT provider_attempts FROM intake_turns WHERE turn_id=%s",
                (ambiguous["turn_id"],),
            ).fetchone() == (1,)
        assert evidence_refs(postgres, cid) == [([software_chunk],), ([],)]
        # Simulate a saved orchestration snapshot carrying obsolete references.
        runtime = client.app.state.intake
        runtime.graph.update_state(
            {"configurable": {"thread_id": f"intake/{cid}"}},
            {"evidence_ids": [software_chunk], "tool_note": "obsolete tool note"},
            as_node="persist",
        )
    with browser(chat(COMPLETE)) as (client, calls):
        headers = login(client, postgres)
        assert send(client, headers, cid, ambiguous) == original and not calls
        snapshot = checkpoint(client, "intake", cid)
        assert snapshot.interrupts and snapshot.values["evidence_ids"] == []
        assert snapshot.values["tool_note"] == ""
        assert send(client, headers, cid, message(version=2))["outcome"] == "preview"
        assert evidence_refs(postgres, cid)[-1] == ([],)


def test_no_op_edit_asks_what_to_change_without_tools(postgres):
    tools = []
    with browser(chat(COMPLETE), chat(COMPLETE), tool_requests=tools) as (client, _):
        headers = login(client, postgres)
        cid = create(client, headers)
        send(client, headers, cid, message())
        edit = message(version=1, phase="ready_to_submit", action="edit")
        reply = send(client, headers, cid, edit)
        assert reply["missing_fields"] == ["edit"]
        assert reply["messages"][-1]["text"] == "What would you like to change?"
        assert len(tools) == 1


def test_software_clarification_does_not_show_application_catalog(postgres):
    with browser(
        chat(intake(intent="software_support", product="VPN")),
        tool_responses=[native_chat("lookup_resources", {"kind": "catalog", "name": None})],
    ) as (client, _):
        headers = login(client, postgres)
        cid = create(client, headers)
        reply = send(client, headers, cid, message("Need help with VPN"))
        assert reply["messages"][-1]["text"] == "What problem or error do you see?"


def test_access_level_clarification_groups_permitted_choices(postgres):
    app_id = uuid4()
    with postgres[0].connect() as db:
        db.execute(
            "INSERT INTO applications (id,name,active,owner_id) VALUES (%s,'Review Portal',true,%s)",
            (app_id, MANAGER),
        )
        db.execute(
            "INSERT INTO access_rules (app_id,level,department) VALUES (%s,'read_only','Operations'), (%s,'edit','Operations')",
            (app_id, app_id),
        )
    with browser(
        chat(
            intake(
                intent="application_access",
                application_name="Review Portal",
                justification="client calls",
            )
        ),
        tool_responses=[
            native_chat("lookup_resources", {"kind": "catalog", "name": "Review Portal"})
        ],
    ) as (client, _):
        headers = login(client, postgres)
        cid = create(client, headers)
        reply = send(client, headers, cid, message("Review Portal access for client calls"))
        assert reply["missing_fields"] == ["level"]
        assert reply["messages"][-1]["text"] == (
            "Which permitted access level do you need? Available information for your request includes Review Portal (edit, read-only)."
        )


def access_app(postgres, name, owner=MANAGER):
    app_id = uuid4()
    with postgres[0].connect() as db:
        db.execute(
            "INSERT INTO applications (id,name,active,owner_id) VALUES (%s,%s,true,%s)",
            (app_id, name, owner),
        )
        db.execute(
            "INSERT INTO access_rules (app_id,level,department) VALUES (%s,'read_only','Operations')",
            (app_id,),
        )
    return app_id


def access_proposal(name, level):
    return chat(
        intake(
            intent="application_access",
            application_name=name,
            level=level,
            justification="client calls",
        )
    )


def submit_access(client, headers, name):
    cid = create(client, headers)
    ready = send(client, headers, cid, message(f"{name} read-only access for client calls"))
    assert ready["phase"] == "ready_to_submit"
    response = confirm(client, keyed(headers), cid)
    assert response.status_code == 201
    return response.json()


def test_ac04_disallowed_level_owner_approval_and_already_held_submission(postgres):
    with postgres[0].connect() as db:
        db.execute("INSERT INTO user_roles VALUES (%s,'approver')", (SUPPORT,))
    try:
        name = "Contract Reports"
        app_id = access_app(postgres, name, owner=SUPPORT)
        with browser(
            access_proposal(name, "edit"),
            access_proposal(name, "read_only"),
            access_proposal(name, "read_only"),
        ) as (client, _):
            headers = login(client, postgres)
            cid = create(client, headers)
            blocked = send(client, headers, cid, message(f"{name} edit access for client calls"))
            assert blocked["missing_fields"] == ["level"]
            assert confirm(client, keyed(headers), cid).status_code == 409
            accepted = send(client, headers, cid, message("Read-only please", 1))
            assert accepted["phase"] == "ready_to_submit"
            response = confirm(client, keyed(headers), cid, 2)
            assert response.status_code == 201
            ticket = response.json()
            tid, aid = UUID(ticket["ticket_id"]), UUID(ticket["approval_id"])
            assert (
                decision(client, keyed(login(client, postgres, "manager")), aid).status_code == 404
            )
            with pytest.raises(Conflict):
                access.fulfill_access(client.app.state.database.engine, aid, uuid4())
            approver = keyed(login(client, postgres, "support"))
            decision_response = decision(client, approver, aid)
            assert decision_response.status_code == 200
            assert decision(client, approver, aid).json() == decision_response.json()
            engine = client.app.state.database.engine
            first = access.fulfill_access(engine, aid, uuid4())
            assert first == access.fulfill_access(engine, aid, uuid4())
            assert first["result_code"] == "fulfilled"
            headers = login(client, postgres)
            detail = client.get(f"/api/tickets/{tid}").json()
            assert detail["status"] == "Fulfilled"
            assert detail["ticket_version"] == 4
            assert {"approved", "started", "fulfilled"} <= {
                event["action"] for event in detail["timeline"]
            }
            repeated = create(client, headers)
            send(client, headers, repeated, message(f"{name} read-only access for client calls"))
            key = keyed(headers)
            duplicate = confirm(client, key, repeated)
            assert (
                duplicate.status_code == 200 and duplicate.json()["result_code"] == "already_held"
            )
            assert duplicate.json()["ticket_id"] is None
            assert confirm(client, key, repeated).json() == duplicate.json()
            with postgres[0].connect() as db:
                assert db.execute(
                    "SELECT ticket_id,rev,requester_id,level FROM access_grants WHERE app_id=%s",
                    (app_id,),
                ).fetchall() == [(tid, 1, REQUESTER, "read_only")]
                assert db.execute(
                    "SELECT count(*) FROM tickets WHERE conversation_id=%s", (repeated,)
                ).fetchone() == (0,)
    finally:
        with postgres[0].connect() as db:
            db.execute("DELETE FROM user_roles WHERE user_id=%s AND role='approver'", (SUPPORT,))


def test_competing_access_approvals_verify_one_grant_and_distinct_receipts_after_restart(
    postgres, monkeypatch
):
    name = "Shared Forecast"
    app_id = access_app(postgres, name)
    with browser(access_proposal(name, "read_only"), access_proposal(name, "read_only")) as (
        client,
        _,
    ):
        headers = login(client, postgres)
        tickets = [submit_access(client, headers, name) for _ in range(2)]
        manager = login(client, postgres, "manager")
        with monkeypatch.context() as patch:
            patch.setattr(client.app.state.recovery, "handoff", lambda *_: None)
            for ticket in tickets:
                assert decision(client, keyed(manager), ticket["approval_id"]).status_code == 200

    # Force the two approved tickets to reach the entitlement insert concurrently.
    barrier = Barrier(2)
    simulate = access.simulate_grant

    def compete(*args):
        barrier.wait(timeout=3)
        return simulate(*args)

    aids = [UUID(ticket["approval_id"]) for ticket in tickets]
    tids = [UUID(ticket["ticket_id"]) for ticket in tickets]
    with monkeypatch.context() as patch, Database(postgres[0].runtime()) as database:
        patch.setattr(access, "simulate_grant", compete)
        recovery = ApprovalRecovery(database)
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(recovery.reconcile, aid) for aid in aids]
            for task in tasks:
                assert task.result(timeout=12) is None
    with Database(postgres[0].runtime()) as database:
        recovery = ApprovalRecovery(database)
        for aid in aids:
            recovery.reconcile(aid)
        outcomes = [access.fulfill_access(database.engine, aid, uuid4()) for aid in aids]
        assert {row["result_code"] for row in outcomes} == {"fulfilled", "already_held"}
    winner = UUID(next(row["ticket_id"] for row in outcomes if row["result_code"] == "fulfilled"))
    loser = next(tid for tid in tids if tid != winner)
    with postgres[0].connect() as db:
        assert db.execute(
            "SELECT ticket_id FROM access_grants WHERE app_id=%s", (app_id,)
        ).fetchall() == [(winner,)]
        receipts = db.execute(
            "SELECT resource_id,idempotency_key FROM command_receipts "
            "WHERE operation='access.complete' AND resource_id=ANY(%s)",
            (tids,),
        ).fetchall()
        assert {row[0] for row in receipts} == set(tids) and len({row[1] for row in receipts}) == 2
        assert db.execute(
            "SELECT audit_details->>'source_ticket_id' FROM ticket_events WHERE ticket_id=%s AND action='fulfilled'",
            (loser,),
        ).fetchone() == (str(winner),)
        assert db.execute(
            "SELECT count(*) FROM approvals WHERE id=ANY(%s) AND workflow_consumed_at IS NOT NULL",
            (aids,),
        ).fetchone() == (2,)
    with browser() as (client, _):
        login(client, postgres)
        detail = client.get(f"/api/tickets/{loser}")
        assert detail.json()["status"] == "Fulfilled" and str(winner) not in detail.text


@pytest.mark.parametrize(
    "interruption", ["after_start", "after_commit", "unconfirmed", "revoked_after_start"]
)
def test_access_approval_recovers_or_hands_off_after_interruption(
    postgres, monkeypatch, interruption
):
    name = f"Access fixture {interruption}"
    app_id = access_app(postgres, name)
    with browser(access_proposal(name, "read_only")) as (client, _):
        ticket = submit_access(client, login(client, postgres), name)
        tid, aid = UUID(ticket["ticket_id"]), UUID(ticket["approval_id"])
        manager = keyed(login(client, postgres, "manager"))
        complete = access._complete

        def interrupt(*args):
            if interruption == "revoked_after_start":
                with postgres[0].connect() as db:
                    db.execute("DELETE FROM access_rules WHERE app_id=%s", (app_id,))
                return complete(*args)
            if interruption == "after_commit":
                complete(*args)
            raise RuntimeError("Injected loss of workflow progress")

        with monkeypatch.context() as patch:
            if interruption == "unconfirmed":
                patch.setattr(access, "simulate_grant", lambda *_: None)
            else:
                patch.setattr(access, "_complete", interrupt)
            response = decision(client, manager, aid)
            assert response.status_code == 200
        with postgres[0].connect() as db:
            started_at, status = db.execute(
                "SELECT fulfillment_started_at,status FROM tickets WHERE id=%s", (tid,)
            ).fetchone()
            assert started_at
            assert (
                status
                == {
                    "after_start": "In progress",
                    "after_commit": "Fulfilled",
                    "unconfirmed": "Needs attention",
                    "revoked_after_start": "Needs attention",
                }[interruption]
            )
    success = interruption in {"after_start", "after_commit"}
    with Database(postgres[0].runtime()) as database:
        recovery = ApprovalRecovery(database)
        recovery.reconcile(aid)
        recovery.reconcile(aid)
    with postgres[0].connect() as db:
        assert db.execute(
            "SELECT status,fulfillment_started_at,support_id FROM tickets WHERE id=%s", (tid,)
        ).fetchone() == (
            "Fulfilled" if success else "Needs attention",
            started_at,
            None if success else SUPPORT,
        )
        assert db.execute(
            "SELECT count(*) FROM access_grants WHERE app_id=%s", (app_id,)
        ).fetchone() == (int(success),)
        assert db.execute(
            "SELECT workflow_consumed_at IS NOT NULL FROM approvals WHERE id=%s", (aid,)
        ).fetchone() == (True,)
        assert db.execute(
            "SELECT count(*) FROM ticket_events WHERE ticket_id=%s AND action='started'", (tid,)
        ).fetchone() == (1,)


def test_stale_access_owner_requires_new_approval_before_start(postgres, monkeypatch):
    name = "Owner Transfer Fixture"
    app_id = access_app(postgres, name)
    with browser(access_proposal(name, "read_only")) as (client, _):
        ticket = submit_access(client, login(client, postgres), name)
        tid, old = UUID(ticket["ticket_id"]), UUID(ticket["approval_id"])
        manager = keyed(login(client, postgres, "manager"))
        with monkeypatch.context() as patch:
            patch.setattr(client.app.state.recovery, "handoff", lambda *_: None)
            assert decision(client, manager, old).status_code == 200
        with postgres[0].connect() as db:
            db.execute("INSERT INTO user_roles VALUES (%s,'approver')", (SUPPORT,))
            db.execute("UPDATE applications SET owner_id=%s WHERE id=%s", (SUPPORT, app_id))
        try:
            engine = client.app.state.database.engine
            with pytest.raises(Conflict):
                access.fulfill_access(engine, old, uuid4())
            client.app.state.recovery.handoff(old, uuid4())
            with postgres[0].connect() as db:
                (replacement,) = db.execute(
                    "SELECT id FROM approvals WHERE ticket_id=%s AND invalidated_at IS NULL AND approver_id=%s",
                    (tid, SUPPORT),
                ).fetchone()
                assert replacement != old
                assert db.execute(
                    "SELECT status,fulfillment_started_at FROM tickets WHERE id=%s",
                    (tid,),
                ).fetchone() == ("Pending approval", None)
                assert db.execute(
                    "SELECT count(*) FROM access_grants WHERE app_id=%s", (app_id,)
                ).fetchone() == (0,)
            assert checkpoint(client, "approval", replacement).interrupts
            with pytest.raises(Conflict):
                access.fulfill_access(engine, old, uuid4())
            approver = keyed(login(client, postgres, "support"))
            response = client.post(
                f"/api/approvals/{replacement}/decision",
                headers=approver,
                json={"decision": "approve", "revision": 1, "ticket_version": 3},
            )
            assert response.status_code == 200
            assert checkpoint(client, "approval", replacement).values["phase"] == "access_fulfilled"
        finally:
            with postgres[0].connect() as db:
                db.execute(
                    "DELETE FROM user_roles WHERE user_id=%s AND role='approver'", (SUPPORT,)
                )


def revise(client, headers, tid, rev, version, **fields):
    return client.patch(
        f"/api/tickets/{tid}",
        headers=headers,
        json={"revision": rev, "ticket_version": version, **fields},
    )


def support_action(client, headers, tid, action, version, rev=1, **fields):
    return client.post(
        f"/api/tickets/{tid}/support-actions",
        headers=headers,
        json={"action": action, "revision": rev, "ticket_version": version, **fields},
    )


def submit_equipment(client, headers, text=TEXT):
    cid = create(client, headers)
    send(client, headers, cid, message(text))
    result = confirm(client, keyed(headers), cid)
    assert result.status_code == 201
    return result.json()


def test_ac05_rejection_revision_reapproval_and_permanent_edit_lock(postgres):
    add_headset(postgres)
    with browser(chat(COMPLETE), chat(COMPLETE)) as (client, _):
        requester = login(client, postgres)
        rejected = submit_equipment(client, requester)
        approved = submit_equipment(client, requester)
        tid, old = approved["ticket_id"], approved["approval_id"]
        manager = login(client, postgres, "manager")
        assert (
            decision(client, keyed(manager), rejected["approval_id"], reject=True).status_code
            == 200
        )
        assert decision(client, keyed(manager), old).status_code == 200
        assert revise(client, keyed(manager), tid, 1, 2, quantity=2).status_code == 404

        requester = login(client, postgres)
        rejection = client.get(f"/api/tickets/{rejected['ticket_id']}").json()
        assert rejection["status"] == "Rejected"
        assert rejection["timeline"][-1]["public_note"] == "Unsupported requirement"
        assert (
            revise(client, keyed(requester), rejected["ticket_id"], 1, 2, quantity=2).status_code
            == 409
        )
        assert revise(client, keyed(requester), tid, 1, 1, quantity=2).status_code == 409
        assert revise(client, keyed(requester), tid, 1, 2, quantity=6).status_code == 422
        assert revise(client, keyed(requester), tid, 1, 2, app_id=str(uuid4())).status_code == 422
        original = client.get(f"/api/tickets/{tid}").json()
        key = keyed(requester)
        response = revise(client, key, tid, 1, 2, justification="Client training")
        assert response.status_code == 200
        revised = response.json()
        assert (revised["revision"], revised["ticket_version"]) == (2, 3)
        assert revise(client, key, tid, 1, 2, justification="Client training").json() == revised
        assert revise(client, key, tid, 1, 2, justification="Different").status_code == 409
        detail = client.get(f"/api/tickets/{tid}").json()
        assert detail["response_due_at"] == original["response_due_at"]
        assert detail["status"] == "Pending approval"
        new = revised["approval_id"]
        assert new != old and checkpoint(client, "approval", new).interrupts

        support = login(client, postgres, "support")
        assert support_action(client, keyed(support), tid, "start", 2).status_code == 404
        manager = login(client, postgres, "manager")
        stale = client.post(
            f"/api/approvals/{old}/decision",
            headers=keyed(manager),
            json={"decision": "approve", "revision": 2, "ticket_version": 3},
        )
        assert stale.status_code == 409
        approved_v2 = client.post(
            f"/api/approvals/{new}/decision",
            headers=keyed(manager),
            json={"decision": "approve", "revision": 2, "ticket_version": 3},
        )
        assert approved_v2.status_code == 200
        support = login(client, postgres, "support")
        assert support_action(client, keyed(support), tid, "start", 4, rev=1).status_code == 409
        assert support_action(client, keyed(support), tid, "start", 4, rev=2).status_code == 200
        requester = login(client, postgres)
        assert revise(client, keyed(requester), tid, 2, 5, quantity=2).status_code == 409
        with postgres[0].connect() as db:
            assert db.execute(
                "SELECT count(*) FROM equipment_allocations WHERE ticket_id=%s", (tid,)
            ).fetchone() == (0,)
            assert db.execute(
                "SELECT invalidated_at IS NOT NULL FROM approvals WHERE id=%s", (old,)
            ).fetchone() == (True,)


def test_racing_revision_and_decision_only_one_can_use_expected_version(postgres):
    from app.services.approvals import record_decision
    from app.services.revisions import revise_ticket

    with browser(chat(COMPLETE)) as (client, _):
        ticket = submit_equipment(client, login(client, postgres))
        tid, aid = UUID(ticket["ticket_id"]), UUID(ticket["approval_id"])
        requester = Actor(REQUESTER, "Requester", frozenset({Role.REQUESTER}))
        owner = Actor(MANAGER, "Manager", frozenset({Role.APPROVER}))
        barrier = Barrier(2)
        engine = client.app.state.database.engine

        def change():
            barrier.wait(timeout=5)
            return revise_ticket(
                engine, requester, tid, 1, 1, {"justification": "New reason"}, str(uuid4()), uuid4()
            )

        def approve():
            barrier.wait(timeout=5)
            return record_decision(
                engine,
                owner,
                approval_id=aid,
                decision="approve",
                revision=1,
                ticket_version=1,
                idempotency_key=str(uuid4()),
                correlation_id=uuid4(),
            )

        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(fn) for fn in (change, approve)]
            errors = [future.exception(timeout=8) for future in futures]
        assert sum(isinstance(error, Conflict) for error in errors) == 1
        assert sum(error is None for error in errors) == 1
        with postgres[0].connect() as db:
            assert db.execute("SELECT version FROM tickets WHERE id=%s", (tid,)).fetchone() == (2,)


def failing_equipment(postgres, client, name, *, quantity=1):
    item = uuid4()
    with postgres[0].connect() as db:
        db.execute(
            "INSERT INTO equipment_items (id,normalized_name,active) VALUES (%s,%s,true)",
            (item, name),
        )
    ticket = submit_equipment(
        client, login(client, postgres), f"I need {quantity} {name} for phone calls"
    )
    manager = login(client, postgres, "manager")
    assert decision(client, keyed(manager), ticket["approval_id"]).status_code == 200
    support = login(client, postgres, "support")
    tid = ticket["ticket_id"]
    assert support_action(client, keyed(support), tid, "start", 2).status_code == 200
    failure = support_action(client, keyed(support), tid, "complete", 3)
    assert failure.status_code == 200 and failure.json()["result_code"] == "needs_attention"
    return item, ticket, support


def test_equipment_retry_replays_once_and_keeps_first_start(postgres):
    name = "retry handset"
    proposal = chat(intake(item=name, quantity=2, justification="phone calls"))
    with browser(proposal) as (client, _):
        item, ticket, support = failing_equipment(postgres, client, name, quantity=2)
        tid = ticket["ticket_id"]
        with postgres[0].connect() as db:
            (started,) = db.execute(
                "SELECT fulfillment_started_at FROM tickets WHERE id=%s", (tid,)
            ).fetchone()
            assert db.execute(
                "SELECT count(*) FROM equipment_allocations WHERE ticket_id=%s", (tid,)
            ).fetchone() == (0,)
            for index in range(2):
                db.execute(
                    "INSERT INTO assets (asset_tag,item_id) VALUES (%s,%s)",
                    (f"RETRY-{index}", item),
                )
        key = keyed(support)
        retry = support_action(client, key, tid, "retry", 4)
        assert retry.status_code == 200 and retry.json()["result_code"] == "in_progress"
        assert support_action(client, key, tid, "retry", 4).json() == retry.json()
        done = support_action(client, keyed(support), tid, "complete", 5)
        assert done.status_code == 200 and done.json()["result_code"] == "fulfilled"
        assert support_action(client, key, tid, "retry", 4).json() == retry.json()
        with postgres[0].connect() as db:
            assert db.execute(
                "SELECT fulfillment_started_at FROM tickets WHERE id=%s", (tid,)
            ).fetchone() == (started,)
            assert db.execute(
                "SELECT count(*) FROM equipment_allocations WHERE ticket_id=%s", (tid,)
            ).fetchone() == (2,)


def test_close_requires_absence_unrecoverable_routing_and_reason(postgres):
    name = "retired adaptor"
    with browser(chat(intake(item=name, quantity=1, justification="phone calls"))) as (client, _):
        item, ticket, support = failing_equipment(postgres, client, name)
        tid = ticket["ticket_id"]
        assert (
            support_action(
                client, keyed(support), tid, "close_failed", 4, note="Out of stock"
            ).status_code
            == 409
        )
        with postgres[0].connect() as db:
            db.execute("UPDATE equipment_items SET active=false WHERE id=%s", (item,))
        recorded = support_action(
            client, keyed(support), tid, "record_work", 4, note="Item retired"
        )
        assert recorded.status_code == 200
        assert support_action(client, keyed(support), tid, "retry", 5).status_code == 409
        assert support_action(client, keyed(support), tid, "close_failed", 5).status_code == 422
        key = keyed(support)
        closed = support_action(client, key, tid, "close_failed", 5, note="Catalog item retired")
        assert closed.status_code == 200 and closed.json()["result_code"] == "failed"
        assert (
            support_action(client, key, tid, "close_failed", 5, note="Catalog item retired").json()
            == closed.json()
        )
        assert support_action(client, keyed(support), tid, "retry", 6).status_code == 409


def test_access_retry_uses_distinct_receipt_and_recovers_after_restart(postgres, monkeypatch):
    name = "Retry Workspace"
    app_id = access_app(postgres, name)
    with browser(access_proposal(name, "read_only")) as (client, _):
        ticket = submit_access(client, login(client, postgres), name)
        tid, aid = UUID(ticket["ticket_id"]), UUID(ticket["approval_id"])
        manager = login(client, postgres, "manager")
        with monkeypatch.context() as patch:
            patch.setattr(access, "simulate_grant", lambda *_: None)
            assert decision(client, keyed(manager), aid).status_code == 200
        assert checkpoint(client, "approval", aid).values["phase"] == "access_handed_off"
        support = login(client, postgres, "support")
        key = keyed(support)
        with monkeypatch.context() as patch:
            patch.setattr(client.app.state.recovery, "recover_ticket", lambda *_: None)
            retry = support_action(client, key, tid, "retry", 4)
            assert retry.status_code == 200 and retry.json()["result_code"] == "in_progress"
        with postgres[0].connect() as db:
            (started,) = db.execute(
                "SELECT fulfillment_started_at FROM tickets WHERE id=%s", (tid,)
            ).fetchone()
    with Database(postgres[0].runtime()) as database:
        recovery = ApprovalRecovery(database)
        recovery.scan()
        recovery.recover_ticket(tid, uuid4())
    with postgres[0].connect() as db:
        assert db.execute(
            "SELECT status,fulfillment_started_at FROM tickets WHERE id=%s", (tid,)
        ).fetchone() == ("Fulfilled", started)
        assert db.execute(
            "SELECT count(*) FROM access_grants WHERE app_id=%s", (app_id,)
        ).fetchone() == (1,)
        assert db.execute(
            "SELECT response_snapshot->>'result_code' FROM command_receipts WHERE resource_id=%s "
            "AND operation='access.complete' ORDER BY idempotency_key",
            (tid,),
        ).fetchall() == [("needs_attention",), ("fulfilled",)]


def test_recovery_verifies_full_allocation_and_blocks_partial_retry(postgres):
    name = "recovery handset"
    with browser(chat(intake(item=name, quantity=2, justification="phone calls"))) as (client, _):
        item, ticket, support = failing_equipment(postgres, client, name, quantity=2)
        tid = UUID(ticket["ticket_id"])

        def allocation(db, suffix):
            (asset,) = db.execute(
                "INSERT INTO assets (asset_tag,item_id) VALUES (%s,%s) RETURNING id",
                (f"RECOVERY-{suffix}", item),
            ).fetchone()
            db.execute(
                "INSERT INTO equipment_allocations (asset_id,item_id,requester_id,ticket_id,rev) "
                "VALUES (%s,%s,%s,%s,1)",
                (asset, item, REQUESTER, tid),
            )

        with postgres[0].connect() as db:
            allocation(db, 1)
        assert support_action(client, keyed(support), tid, "retry", 4).status_code == 409
        assert (
            support_action(
                client, keyed(support), tid, "close_failed", 4, note="Uncertain"
            ).status_code
            == 409
        )
        unverified = support_action(client, keyed(support), tid, "reconcile", 4)
        assert (
            unverified.status_code == 200 and unverified.json()["result_code"] == "needs_attention"
        )
        with postgres[0].connect() as db:
            allocation(db, 2)
        key = keyed(support)
        verified = support_action(client, key, tid, "reconcile", 5)
        assert verified.status_code == 200 and verified.json()["result_code"] == "fulfilled"
        assert support_action(client, key, tid, "reconcile", 5).json() == verified.json()


def test_access_retry_after_owner_change_needs_fresh_approval_same_revision(postgres, monkeypatch):
    name = "Retry Owner Workspace"
    app_id = access_app(postgres, name)
    with browser(access_proposal(name, "read_only")) as (client, _):
        ticket = submit_access(client, login(client, postgres), name)
        tid, old = ticket["ticket_id"], ticket["approval_id"]
        manager = keyed(login(client, postgres, "manager"))
        with monkeypatch.context() as patch:
            patch.setattr(access, "simulate_grant", lambda *_: None)
            assert decision(client, manager, old).status_code == 200
        with postgres[0].connect() as db:
            (started,) = db.execute(
                "SELECT fulfillment_started_at FROM tickets WHERE id=%s", (tid,)
            ).fetchone()
            db.execute("INSERT INTO user_roles VALUES (%s,'approver')", (SUPPORT,))
            db.execute("UPDATE applications SET owner_id=%s WHERE id=%s", (SUPPORT, app_id))
        try:
            requester = login(client, postgres)
            assert (
                revise(client, keyed(requester), tid, 1, 4, justification="New reason").status_code
                == 409
            )
            support = login(client, postgres, "support")
            rerouted = support_action(client, keyed(support), tid, "retry", 4)
            assert (
                rerouted.status_code == 200
                and rerouted.json()["result_code"] == "reapproval_required"
            )
            new = rerouted.json()["approval_id"]
            assert new != old and checkpoint(client, "approval", new).interrupts
            approved = client.post(
                f"/api/approvals/{new}/decision",
                headers=keyed(support),
                json={"decision": "approve", "revision": 1, "ticket_version": 5},
            )
            assert approved.status_code == 200
            with postgres[0].connect() as db:
                assert db.execute(
                    "SELECT status,current_rev,fulfillment_started_at FROM tickets WHERE id=%s",
                    (tid,),
                ).fetchone() == ("Fulfilled", 1, started)
                assert db.execute(
                    "SELECT count(*) FROM access_grants WHERE app_id=%s", (app_id,)
                ).fetchone() == (1,)
        finally:
            with postgres[0].connect() as db:
                db.execute(
                    "DELETE FROM user_roles WHERE user_id=%s AND role='approver'", (SUPPORT,)
                )


@pytest.mark.parametrize(("count", "status"), [(1, "Needs attention"), (2, "Fulfilled")])
def test_periodic_recovery_checks_interrupted_equipment_allocations(postgres, count, status):
    name = f"recovery cable {count}"
    item = uuid4()
    with postgres[0].connect() as db:
        db.execute(
            "INSERT INTO equipment_items (id,normalized_name,active) VALUES (%s,%s,true)",
            (item, name),
        )
    with browser(chat(intake(item=name, quantity=2, justification="phone calls"))) as (client, _):
        ticket = submit_equipment(
            client, login(client, postgres), f"I need 2 {name} for phone calls"
        )
        assert (
            decision(
                client, keyed(login(client, postgres, "manager")), ticket["approval_id"]
            ).status_code
            == 200
        )
        tid = UUID(ticket["ticket_id"])
        support = login(client, postgres, "support")
        assert support_action(client, keyed(support), tid, "start", 2).status_code == 200
        with postgres[0].connect() as db:
            for index in range(count):
                (asset,) = db.execute(
                    "INSERT INTO assets (asset_tag,item_id) VALUES (%s,%s) RETURNING id",
                    (f"INTERRUPTED-{count}-{index}", item),
                ).fetchone()
                db.execute(
                    "INSERT INTO equipment_allocations (asset_id,item_id,requester_id,ticket_id,rev) "
                    "VALUES (%s,%s,%s,%s,1)",
                    (asset, item, REQUESTER, tid),
                )
    with Database(postgres[0].runtime()) as database:
        recovery = ApprovalRecovery(database)
        # The scan checks a bounded, ordered batch, so unrelated active work cannot hide this attempt.
        for _ in range(3):
            recovery.scan()
    with postgres[0].connect() as db:
        assert db.execute("SELECT status,version FROM tickets WHERE id=%s", (tid,)).fetchone() == (
            status,
            4,
        )
        assert db.execute(
            "SELECT count(*) FROM equipment_allocations WHERE ticket_id=%s", (tid,)
        ).fetchone() == (count,)
        assert db.execute(
            "SELECT count(*) FROM command_receipts WHERE operation='ticket.reconcile' AND resource_id=%s",
            (tid,),
        ).fetchone() == (1,)


def test_recovery_reroutes_consumed_equipment_handoff_before_start(postgres):
    with browser(chat(COMPLETE)) as (client, _):
        ticket = submit_equipment(client, login(client, postgres))
        tid, old = UUID(ticket["ticket_id"]), UUID(ticket["approval_id"])
        assert decision(client, keyed(login(client, postgres, "manager")), old).status_code == 200
        with postgres[0].connect() as db:
            assert db.execute(
                "SELECT workflow_consumed_at IS NOT NULL FROM approvals WHERE id=%s", (old,)
            ).fetchone() == (True,)
            db.execute("INSERT INTO user_roles VALUES (%s,'approver')", (SUPPORT,))
            db.execute("UPDATE users SET manager_id=%s WHERE id=%s", (SUPPORT, REQUESTER))
    try:
        with Database(postgres[0].runtime()) as database:
            recovery = ApprovalRecovery(database)
            for _ in range(3):
                recovery.scan()
        with postgres[0].connect() as db:
            (replacement,) = db.execute(
                "SELECT id FROM approvals WHERE ticket_id=%s AND approver_id=%s AND invalidated_at IS NULL",
                (tid, SUPPORT),
            ).fetchone()
            assert replacement != old
            assert db.execute(
                "SELECT current_rev,status,fulfillment_started_at FROM tickets WHERE id=%s", (tid,)
            ).fetchone() == (1, "Pending approval", None)
    finally:
        with postgres[0].connect() as db:
            db.execute("UPDATE users SET manager_id=%s WHERE id=%s", (MANAGER, REQUESTER))
            db.execute("DELETE FROM user_roles WHERE user_id=%s AND role='approver'", (SUPPORT,))


def test_access_revision_revalidates_level_and_grants_against_fresh_approval(postgres):
    name = "Revision Access"
    app = access_app(postgres, name)
    with browser(access_proposal(name, "read_only")) as (client, _):
        headers = login(client, postgres)
        ticket = submit_access(client, headers, name)
        tid, old = ticket["ticket_id"], ticket["approval_id"]
        assert revise(client, keyed(headers), tid, 1, 1, level="edit").status_code == 422
        assert client.get(f"/api/tickets/{tid}").json()["ticket_version"] == 1
        result = revise(client, keyed(headers), tid, 1, 1, justification="Customer handover")
        assert result.status_code == 200
        new = result.json()["approval_id"]
        manager = login(client, postgres, "manager")
        assert decision(client, keyed(manager), old).status_code == 409
        response = client.post(
            f"/api/approvals/{new}/decision",
            headers=keyed(manager),
            json={"decision": "approve", "revision": 2, "ticket_version": 2},
        )
        assert response.status_code == 200
        with postgres[0].connect() as db:
            assert db.execute(
                "SELECT rev,level FROM access_grants WHERE app_id=%s", (app,)
            ).fetchall() == [(2, "read_only")]
