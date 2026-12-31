"""An isolated wait for a single immutable approval instance."""

from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from app.ai.runtime import waiting
from app.services.authorization import Conflict

ACCESS_TERMINAL = frozenset({"access_fulfilled", "access_handed_off"})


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


def build_approval_graph(saver, load, execute_access=None):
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
    if execute_access is None:
        graph.add_edge("reconcile", END)
    else:

        def grant(state: ApprovalState):
            execute_access()
            current = load()
            if (
                not current
                or reference(current) != reference(state)
                or current["phase"] not in ACCESS_TERMINAL
            ):
                raise Conflict
            return current

        graph.add_node("grant_access", grant)
        graph.add_conditional_edges(
            "reconcile", lambda s: "grant_access" if s["phase"] == "access_ready" else END
        )
        graph.add_edge("grant_access", END)
    return graph.compile(checkpointer=saver)


def advance(graph, config, current: ApprovalState):
    saved = graph.get_state(config)
    paused = saved.values.get("phase") == "pending" and waiting(
        saved, "decision_wait", reference(current)
    )
    if paused and current["phase"] == "pending":
        return current
    if (
        not saved.next
        and saved.values == current
        and current["phase"] not in {"pending", "access_ready"}
    ):
        return current
    # A decision may predate the very first checkpoint or a partial resume.
    entry = Command(resume={"approval_id": current["approval_id"]}) if paused else current
    graph.invoke(entry, config, durability="sync")
    saved = graph.get_state(config)
    if current["phase"] == "access_ready":
        if (
            saved.next
            or saved.values.get("phase") not in ACCESS_TERMINAL
            or any(saved.values.get(key) != value for key, value in reference(current).items())
        ):
            raise Conflict
        return saved.values
    if saved.values != current:
        raise Conflict
    if current["phase"] == "pending":
        if not waiting(saved, "decision_wait", reference(current)):
            raise Conflict
    elif saved.next:
        raise Conflict
    return current
