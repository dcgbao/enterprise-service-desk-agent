"""T13 native call, dispatcher and read-only resource tests."""

import json
from dataclasses import replace
from uuid import uuid4

import httpx2
import pytest
from langchain_core.messages import AIMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from model_fixture import native_chat, vector
from postgres_fixture import disposable_postgres
from pydantic import ValidationError
from test_model_adapter import adapter, costs, counters, new_turn

from app.ai import limits, prompts
from app.ai.tools import (
    ToolSession,
    draft_action_plan,
    find_related_tickets,
    lookup_resources,
    schemas,
    search_policy,
)
from app.db.connections import Database
from app.db.initialize import initialize
from app.db.seed import REQUESTER
from app.db.seed_enterprise import ENG_DEV, seed_enterprise
from app.services.authorization import Actor, Role

REQUESTER_ACTOR = Actor(REQUESTER, "Requester", frozenset({Role.REQUESTER}))
ENGINEER = Actor(ENG_DEV, "Engineer", frozenset({Role.REQUESTER}))


def call(name, args, ref="call_fixture"):
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": ref}],
        response_metadata={"finish_reason": "tool_calls"},
    )


@pytest.mark.parametrize(
    ("schema", "args"),
    [
        (search_policy, {"query": "x" * 501}),
        (search_policy, {"query": 1}),
        (search_policy, {"query": "VPN", "user_id": str(uuid4())}),
        (lookup_resources, {"kind": "catalog"}),
        (lookup_resources, {"kind": "approvals", "name": None}),
        (lookup_resources, {"kind": "assets", "name": "\x00"}),
        (find_related_tickets, {"category": "access", "ticket_id": str(uuid4())}),
        (draft_action_plan, {"purpose": "approve", "evidence_ids": []}),
        (draft_action_plan, {"purpose": "submit", "evidence_ids": ["made-up"]}),
        (draft_action_plan, {"purpose": "submit", "evidence_ids": [str(uuid4())] * 2}),
    ],
)
def test_tool_schema_is_strict(schema, args):
    with pytest.raises(ValidationError):
        schema.model_validate(args)


def test_phase_contracts_are_strict_and_required_on_wire():
    for phase, names in {
        "intake": {"lookup_resources", "find_related_tickets"},
        "evidence": {"search_policy"},
        "planning": {"find_related_tickets", "draft_action_plan"},
    }.items():
        tools = [convert_to_openai_tool(tool, strict=True)["function"] for tool in schemas(phase)]
        assert {tool["name"] for tool in tools} == names
        for tool in tools:
            assert tool["strict"] and not tool["parameters"]["additionalProperties"]
            assert set(tool["parameters"]["required"]) == set(tool["parameters"]["properties"])
    assert not schemas("approval")


@pytest.fixture(scope="module")
def tools_database():
    with disposable_postgres() as settings:
        initialize(settings)
        seed_enterprise(settings)
        with Database(settings.runtime()) as database:
            yield settings, database.engine


@pytest.fixture
def desk(tools_database, monkeypatch):
    settings, engine = tools_database
    with settings.connect() as db:
        db.execute("DELETE FROM daily_model_usage")
    monkeypatch.setattr(limits, "_THROTTLE", limits.UserThrottle())

    class Counter:
        def encode_ordinary(self, text):
            return text.split()

    monkeypatch.setattr(prompts.tiktoken, "get_encoding", lambda _: Counter())
    return settings, engine


def test_native_optional_lookup_with_call_id_and_shared_accounting(desk):
    settings, engine = desk
    turn = new_turn(settings, REQUESTER_ACTOR)
    response = native_chat(
        "lookup_resources", {"kind": "catalog", "name": "headset"}, finish="stop"
    )
    model, seen = adapter(engine, response)
    selection = model.select_tool(
        turn, "Headset choices", tools=schemas("intake"), context={"category": "equipment"}
    )
    assert selection.outcome == "success"
    assert set(seen[0]).isdisjoint({"response_format"})
    assert seen[0]["parallel_tool_calls"] is False
    assert seen[0]["tool_choice"] == "auto"
    assert counters(engine, turn) == (1, 0) and costs(engine)[1] > 0
    session = ToolSession(model, turn, {"category": "equipment"}, ["quantity"])
    result = session.dispatch("intake", selection.value)
    assert result.outcome == "success" and result.message.tool_call_id == "call_fixture"
    assert json.loads(result.message.content)["choices"][0]["name"] == "headset"
    assert session.dispatch("intake", selection.value).outcome == "duplicate_call"


@pytest.mark.parametrize(
    "reply",
    [
        native_chat("approve_ticket", {}),
        native_chat("search_policy", {"query": "VPN"}),
        native_chat("lookup_resources", {"kind": "catalog", "name": None, "requester": "foreign"}),
        native_chat("lookup_resources", '{"kind":"catalog","kind":"assets","name":null}'),
    ],
)
def test_rejected_native_response_spends_at_most_one_repair(desk, reply):
    settings, engine = desk
    turn = new_turn(settings, REQUESTER_ACTOR)
    model, seen = adapter(engine, reply, reply)
    result = model.select_tool(turn, "safe", tools=schemas("intake"), context={})
    assert result.outcome == "invalid_output" and result.value is None
    assert len(seen) == 2 and counters(engine, turn) == (2, 1)


def test_tool_timeout_cannot_retry_after_turn_allowance(desk):
    settings, engine = desk
    turn = new_turn(settings, REQUESTER_ACTOR)
    with settings.connect() as db:
        db.execute("UPDATE intake_turns SET retries_used=1 WHERE turn_id=%s", (turn.turn_id,))
    model, seen = adapter(engine, httpx2.ReadTimeout("private timeout"))
    result = model.select_tool(turn, "safe", tools=schemas("intake"), context={})
    assert result.outcome == "timeout" and len(seen) == 1 and counters(engine, turn) == (1, 1)


def test_dispatch_rechecks_owner_role_and_phase(desk):
    settings, engine = desk
    turn = new_turn(settings, REQUESTER_ACTOR)
    model, seen = adapter(engine)
    message = call("lookup_resources", {"kind": "assets", "name": None})
    session = ToolSession(model, replace(turn, actor=ENGINEER), {"category": "equipment"}, [])
    assert session.dispatch("intake", message).outcome == "inaccessible"
    assert session.dispatch("approval", message).outcome == "invalid_call"
    assert session.dispatch("intake", call("allocate_equipment", {})).outcome == "invalid_call"
    assert (
        session.dispatch(
            "intake",
            AIMessage(
                content='{"name":"lookup_resources"}', response_metadata={"finish_reason": "stop"}
            ),
        ).outcome
        == "skipped"
    )
    with settings.connect() as db:
        db.execute("DELETE FROM user_roles WHERE user_id=%s AND role='requester'", (REQUESTER,))
    try:
        session = ToolSession(model, turn, {"category": "equipment"}, [])
        assert session.dispatch("intake", message).outcome == "inaccessible"
    finally:
        with settings.connect() as db:
            db.execute("INSERT INTO user_roles VALUES (%s,'requester')", (REQUESTER,))
    assert not seen


def test_personal_resources_and_department_catalog_match_t11(desk):
    settings, engine = desk
    turn = new_turn(settings, ENGINEER)
    model, _ = adapter(engine)
    session = ToolSession(model, turn, {"category": "access"}, [])

    def choices(kind, ref):
        answer = session.dispatch(
            "intake", call("lookup_resources", {"kind": kind, "name": None}, ref)
        )
        assert answer.outcome == "success"
        return {(row.name, row.asset_tag, row.level) for row in answer.value.choices}

    with settings.connect() as db:
        expected = db.execute(
            "SELECT a.name,NULL,r.level FROM applications a JOIN access_rules r ON r.app_id=a.id "
            "WHERE a.active AND r.department='Engineering' ORDER BY a.name,r.level LIMIT 10"
        ).fetchall()
        assets = db.execute(
            "SELECT i.normalized_name,a.asset_tag,NULL FROM equipment_allocations x JOIN assets a "
            "ON a.id=x.asset_id JOIN equipment_items i ON i.id=a.item_id "
            "WHERE x.requester_id=%s ORDER BY i.normalized_name,a.asset_tag LIMIT 10",
            (ENG_DEV,),
        ).fetchall()
        grants = db.execute(
            "SELECT a.name,NULL,g.level FROM access_grants g JOIN applications a ON a.id=g.app_id "
            "WHERE g.requester_id=%s ORDER BY a.name,g.level LIMIT 10",
            (ENG_DEV,),
        ).fetchall()
    assert choices("catalog", "catalog") == set(expected)
    assert choices("assets", "assets") == set(assets)
    assert choices("grants", "grants") == set(grants)
    assert expected


def test_related_matches_require_complete_normalized_owned_scope(desk):
    settings, engine = desk
    with settings.connect() as db:
        row = db.execute(
            "SELECT t.id,t.requester_id,r.product,r.symptoms FROM tickets t JOIN revisions r "
            "ON r.ticket_id=t.id AND r.rev=t.current_rev WHERE t.category='software' "
            "AND t.status='Open' ORDER BY t.id LIMIT 1"
        ).fetchone()
    related_id, owner, product, symptoms = row
    actor = Actor(owner, "Requester", frozenset({Role.REQUESTER}))
    turn = new_turn(settings, actor)
    model, _ = adapter(engine)
    args = {"category": "software"}
    fields = {
        "category": "software",
        "product": f"  {product.upper()}  ",
        "symptoms": " \t ".join(symptoms.upper().split()),
    }
    session = ToolSession(model, turn, fields, [])
    result = session.dispatch("planning", call("find_related_tickets", args))
    assert result.outcome == "success"
    assert related_id in {ticket.ticket_id for ticket in result.value.tickets}
    assert all(
        ticket.status not in {"Rejected", "Resolved", "Fulfilled", "Failed"}
        for ticket in result.value.tickets
    )
    assert len(result.value.tickets) <= 3
    other = next(person for person in (REQUESTER_ACTOR, ENGINEER) if person.user_id != owner)
    foreign = ToolSession(model, new_turn(settings, other), fields, [])
    reply = foreign.dispatch("planning", call("find_related_tickets", args))
    assert related_id not in {ticket.ticket_id for ticket in reply.value.tickets}
    incomplete = ToolSession(model, turn, {"category": "software", "product": product}, [])
    assert incomplete.dispatch("planning", call("find_related_tickets", args)).value.tickets == []


def test_search_limits_and_advisory_citations(desk):
    settings, engine = desk
    turn = new_turn(settings, REQUESTER_ACTOR)
    active_id, inactive_id = uuid4(), uuid4()
    with settings.connect() as db:
        for version, active, chunk_id in [(1, False, inactive_id), (2, True, active_id)]:
            doc = db.execute(
                "INSERT INTO kb_documents (slug,version,title,audience,active,content_hash,embedding_model) "
                "VALUES ('vpn-tool-test',%s,'VPN','employees',%s,'fixture','text-embedding-3-small') RETURNING id",
                (version, active),
            ).fetchone()[0]
            db.execute(
                "INSERT INTO kb_chunks (id,document_id,ordinal,section,text,embedding) "
                "VALUES (%s,%s,0,'VPN','VPN check',%s::vector)",
                (chunk_id, doc, json.dumps([0.1] * 1536)),
            )
    model, seen = adapter(engine, vector(), vector())
    session = ToolSession(
        model, turn, {"category": "software", "product": "VPN", "symptoms": "fails"}, []
    )

    def ask(query, ref):
        return session.dispatch("evidence", call("search_policy", {"query": query}, ref))

    assert [p.chunk_id for p in ask("VPN DNS", "one").value.passages] == [active_id]
    assert ask(" vpn   dns ", "two").outcome == "duplicate_call"
    assert ask("VPN connection", "three").outcome == "success"
    assert ask("VPN again", "four").outcome == "retrieval_limit"
    plan = session.dispatch(
        "planning",
        call(
            "draft_action_plan",
            {
                "purpose": "troubleshoot",
                "evidence_ids": [str(active_id)],
            },
            "plan",
        ),
    )
    assert plan.value.steps[0].evidence_ids == [active_id]
    assert len(seen) == 2 and counters(engine, turn) == (2, 0)
    forged = ToolSession(model, turn, {"category": "software"}, [])
    assert (
        forged.dispatch(
            "planning",
            call(
                "draft_action_plan",
                {
                    "purpose": "troubleshoot",
                    "evidence_ids": [str(inactive_id)],
                },
            ),
        ).outcome
        == "invalid_evidence"
    )
    with settings.connect() as db:
        db.execute("UPDATE users SET active=false WHERE id=%s", (REQUESTER,))
    try:
        assert (
            forged.dispatch(
                "evidence", call("search_policy", {"query": "private"}, "blocked")
            ).outcome
            == "inaccessible"
        )
    finally:
        with settings.connect() as db:
            db.execute("UPDATE users SET active=true WHERE id=%s", (REQUESTER,))


def test_closed_turn_and_deadline_stop_before_lookup(desk):
    settings, engine = desk
    model, _ = adapter(engine)
    for seconds, expected in [(-1, "deadline"), (45, "turn_closed")]:
        turn = new_turn(settings, REQUESTER_ACTOR, seconds=seconds)
        if expected == "turn_closed":
            with settings.connect() as db:
                db.execute(
                    "UPDATE intake_turns SET outcome='preview' WHERE turn_id=%s", (turn.turn_id,)
                )
        result = ToolSession(model, turn, {"category": "equipment"}, []).dispatch(
            "intake", call("lookup_resources", {"kind": "catalog", "name": None})
        )
        assert result.outcome == expected and result.message.status == "error"


def test_database_tool_timeout_returns_call_linked_error(desk, monkeypatch, caplog):
    import psycopg
    from sqlalchemy.exc import OperationalError

    from app.services import resources

    settings, engine = desk
    model, _ = adapter(engine)
    turn = new_turn(settings, REQUESTER_ACTOR)

    def timeout(*args):
        raise OperationalError("private SQL sentinel", {}, psycopg.errors.QueryCanceled())

    monkeypatch.setattr(resources, "lookup", timeout)
    session = ToolSession(model, turn, {"category": "equipment"}, [])
    result = session.dispatch("intake", call("lookup_resources", {"kind": "assets", "name": None}))
    assert result.outcome == "timeout"
    assert result.message.tool_call_id == "call_fixture" and result.message.status == "error"
    assert "private SQL sentinel" not in caplog.text + result.message.content


def test_submission_plan_uses_validated_details_and_missing_fields(desk):
    settings, engine = desk
    model, _ = adapter(engine)
    turn = new_turn(settings, REQUESTER_ACTOR)
    request = call("draft_action_plan", {"purpose": "submit", "evidence_ids": []})
    fields = {"category": "equipment", "item": "headset", "quantity": 2}
    incomplete = ToolSession(model, turn, fields, []).dispatch("planning", request)
    assert incomplete.value.steps == [] and incomplete.value.missing_inputs == ["justification"]
    complete = ToolSession(
        model, turn, {**fields, "justification": "Team call coverage"}, []
    ).dispatch("planning", request)
    assert complete.value.missing_inputs == []
    assert "2 × headset" in complete.value.steps[0].instruction
    assert counters(engine, turn) == (0, 0)


def test_software_lookup_refuses_catalog_and_allows_personal_resources(desk):
    settings, engine = desk
    model, _ = adapter(engine)
    turn = new_turn(settings, ENGINEER)
    session = ToolSession(model, turn, {"category": "software"}, [])
    results = {
        kind: session.dispatch(
            "intake", call("lookup_resources", {"kind": kind, "name": None}, kind)
        )
        for kind in ("catalog", "assets", "grants")
    }
    assert results["catalog"].outcome == "out_of_phase"
    assert results["catalog"].message.status == "error"
    assert results["catalog"].message.tool_call_id == "catalog"
    for kind in ("assets", "grants"):
        assert results[kind].outcome == "success"
