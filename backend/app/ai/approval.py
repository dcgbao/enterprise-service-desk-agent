"""An isolated wait for a single immutable approval instance."""

from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from app.ai.runtime import waiting
from app.services.authorization import Conflict


class ApprovalState(TypedDict):
    approval_id: str
    ticket_id: str
    revision: int
    phase: str


def reference(state: ApprovalState):
    return {k: state[k] for k in ("approval_id", "ticket_id", "revision")}


def decision_wait(state: ApprovalState):
    # LangGraph re-enters this node on resume. No side effects before interrupt.
    resumed = interrupt(reference(state))
    if resumed != {"approval_id": state["approval_id"]}:
        raise Conflict
    return {"phase": "decided"}


def build_approval_graph(saver, load):
    def reconcile(state: ApprovalState):
        current = load()
        if not current or reference(current) != reference(state) or current["phase"] == "pending":
            raise Conflict
        return current

    graph = StateGraph(ApprovalState)
    graph.add_node("decision_wait", decision_wait)
    graph.add_node("reconcile", reconcile)
    graph.add_conditional_edges(
        START, lambda s: "decision_wait" if s["phase"] == "pending" else "reconcile"
    )
    graph.add_edge("decision_wait", "reconcile")
    graph.add_edge("reconcile", END)
    return graph.compile(checkpointer=saver)


def advance(graph, config, current: ApprovalState):
    saved = graph.get_state(config)
    paused = saved.values.get("phase") == "pending" and waiting(
        saved, "decision_wait", reference(current)
    )
    if paused and current["phase"] == "pending":
        return
    if not saved.next and saved.values == current and current["phase"] != "pending":
        return
    # A decision may predate the very first checkpoint or a partial resume.
    entry = Command(resume={"approval_id": current["approval_id"]}) if paused else current
    graph.invoke(entry, config, durability="sync")
    saved = graph.get_state(config)
    if saved.values != current:
        raise Conflict
    if current["phase"] == "pending":
        if not waiting(saved, "decision_wait", reference(current)):
            raise Conflict
    elif saved.next:
        raise Conflict
