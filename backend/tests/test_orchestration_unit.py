"""Exercise real LangGraph wait and resume behavior without external services."""

from unittest.mock import Mock
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pydantic import ValidationError

from app.ai.approval import advance, build_approval_graph
from app.services.authorization import Conflict
from app.services.conversations import TurnRequest


def test_pending_wait_reused_and_resume_contains_only_reference():
    state = {
        "approval_id": str(uuid4()),
        "ticket_id": str(uuid4()),
        "revision": 3,
        "phase": "pending",
    }
    config = {"configurable": {"thread_id": f"approval/{state['approval_id']}"}}
    saver = InMemorySaver()
    load = Mock()
    graph = build_approval_graph(saver, load)
    advance(graph, config, state)
    paused = graph.get_state(config)
    assert paused.next == ("decision_wait",)
    graph = build_approval_graph(saver, load)
    advance(graph, config, state)
    assert graph.get_state(config).config == paused.config
    load.assert_not_called()
    invoke = Mock(wraps=graph.invoke)
    graph.invoke = invoke
    decided = {**state, "phase": "rejected"}
    load.return_value = decided
    advance(graph, config, decided)
    entry = invoke.call_args.args[0]
    assert isinstance(entry, Command) and entry.resume == {"approval_id": state["approval_id"]}
    assert invoke.call_args.kwargs["durability"] == "sync"
    assert graph.get_state(config).values == decided
    advance(graph, config, decided)
    load.assert_called_once()


@pytest.mark.parametrize(
    "change", [None, {"revision": 2}, {"phase": "pending"}, {"ticket_id": str(uuid4())}]
)
def test_recheck_rejects_stale_resume(change):
    pending = {
        "approval_id": str(uuid4()),
        "ticket_id": str(uuid4()),
        "revision": 1,
        "phase": "pending",
    }
    config = {"configurable": {"thread_id": f"approval/{pending['approval_id']}"}}
    current = {**pending, "phase": "handed_off"}
    graph = build_approval_graph(InMemorySaver(), lambda: {**current, **change} if change else None)
    advance(graph, config, pending)
    with pytest.raises(Conflict):
        advance(graph, config, current)
    assert graph.get_state(config).values != current


@pytest.mark.parametrize("text", ["", None, "  ", "\u200b", "invalid\ud800", "a" * 4001])
def test_invalid_turn_text(text):
    with pytest.raises(ValidationError):
        TurnRequest(turn_id=uuid4(), text=text, phase="collecting", draft_version=0)
