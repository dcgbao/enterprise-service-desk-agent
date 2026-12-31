"""Synchronous intake. Checkpoints describe progress, PostgreSQL owns the draft."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt
from sqlalchemy import Engine

from app.ai import software
from app.ai.adapter import ModelAdapter
from app.ai.contracts import REQUIRED, Intent
from app.ai.limits import Blocked, Turn
from app.ai.runtime import graph_lock, report, waiting
from app.ai.tools import Phase, RelatedResult, ResourcesResult, ToolSession, schemas
from app.ai.validation import IntakeProposal
from app.db.connections import Database
from app.services import conversations as store
from app.services.authorization import Conflict, Inaccessible
from app.services.intake import Category, DraftPhase, get_latest_draft
from app.services.priority import MAX_PRIORITY_EVIDENCE_LENGTH

CATEGORIES = {
    Intent.EQUIPMENT: Category.EQUIPMENT,
    Intent.ACCESS: Category.ACCESS,
    Intent.SOFTWARE: Category.SOFTWARE,
}
PRIORITY_FIELDS = ("reported_impact", "reported_urgency")
QUESTIONS = {
    "intent": "Do you need equipment, software help, or application access?",
    "item": "Which active equipment item do you need?",
    "quantity": "How many units do you need, from 1 to 5?",
    "justification": "What business need will this address?",
    "product": "Which software product is affected?",
    "symptom": "What problem or error do you see?",
    "application_name": "Which application do you need access to?",
    "level": "Which permitted access level do you need?",
    "reported_impact": "Does this affect you, your team, or the organization?",
    "reported_urgency": "Is work blocked, degraded, or routine?",
    "edit": "What would you like to change?",
}
RETRY = "No ticket was created. Your draft is saved. Send the details again to continue."
WAIT_OUTCOMES = frozenset({"clarify", "preview", "guidance", "escalation_offer"})
EDITABLE_FIELDS = (
    "category",
    "item",
    "item_id",
    "quantity",
    "justification",
    "application_name",
    "app_id",
    "level",
    "product",
    "symptoms",
    "environment",
    "reported_impact",
    "reported_urgency",
    "priority_evidence",
)


class IntakeState(TypedDict):
    conversation_id: str
    turn_id: str
    phase: str
    draft_version: int
    fields: dict
    gaps: list[str]
    question: str
    tool_note: str
    tried_queries: list[str]
    evidence_ids: list[str]
    citations: list[str]
    steps: int
    deadline_at: str
    provider_attempts: int
    retries_used: int
    outcome: str


@dataclass(frozen=True)
class DraftCandidate:
    fields: dict
    gaps: list[str]
    evidence_ids: list[str]


@dataclass
class Context:
    engine: Engine
    model: ModelAdapter
    work: store.Work
    limit: int
    candidate: DraftCandidate | None = None

    def step(self, count=1):
        return store.step(self.engine, self.work, self.limit, count)


def initial(work):
    draft = work.draft
    evidence_ids = []
    if (
        draft
        and draft.phase in {DraftPhase.COLLECTING, DraftPhase.READY_TO_ESCALATE}
        and "intent" not in draft.missing_fields
        and work.request.action != "cancel"
        and store.software_problem(draft.validated_fields)
    ):
        evidence_ids = list(draft.evidence_refs)
    return IntakeState(
        conversation_id=str(work.turn.conversation_id),
        turn_id=str(work.turn.turn_id),
        phase=draft.phase.value if draft else "collecting",
        draft_version=work.version,
        fields=dict(draft.validated_fields) if draft else {},
        gaps=list(draft.missing_fields) if draft else [],
        question="",
        tool_note="",
        tried_queries=[],
        evidence_ids=evidence_ids,
        citations=[],
        outcome="",
        **work.counters,
    )


def _merge(previous: dict, proposal: IntakeProposal, work: store.Work):
    """Only grounded, category-appropriate T08 facts cross the T06 boundary."""
    intent = proposal.parsed.intent
    category = CATEGORIES[intent].value
    fields = dict(previous) if previous.get("category") == category else {}
    fields["category"] = category
    sources = dict(fields.get("_sources", {}))
    names = [*REQUIRED[intent], *PRIORITY_FIELDS]
    if intent == Intent.SOFTWARE:
        names.append("environment")
    if (
        intent == Intent.ACCESS
        and proposal.parsed.application_name is not None
        and fields.get("app_id") != proposal.facts.get("app_id")
    ):
        fields.pop("level", None)
        sources.pop("level", None)
    for name in names:
        target = "symptoms" if name == "symptom" else name
        ref = {"item": "item_id", "application_name": "app_id"}.get(name)
        if name in proposal.facts:
            fields[target] = proposal.facts[name]
            if ref:
                fields[ref] = proposal.facts[ref]
            span = proposal.spans[name]
            sources[target] = [str(span.turn_id), span.start, span.end]
        elif getattr(proposal.parsed, name) is not None:
            # An invalid explicit correction must not silently retain the earlier value.
            fields.pop(target, None)
            sources.pop(target, None)
            if ref:
                fields.pop(ref, None)
    fields["_sources"] = sources
    excerpts = dict(fields.get("_priority_quotes", {}))
    texts = {m.turn_id: m.text for m in work.history}
    texts[work.turn.turn_id] = work.request.text
    for name in PRIORITY_FIELDS:
        if name in proposal.facts:
            span = proposal.spans[name]
            excerpts[name] = texts[span.turn_id][span.start : span.end]
        elif name not in fields:
            excerpts.pop(name, None)
    evidence = "\n".join(dict.fromkeys(excerpts.values()))
    if len(evidence) > MAX_PRIORITY_EVIDENCE_LENGTH:
        for name in excerpts:
            fields.pop(name, None)
            sources.pop(name, None)
        evidence, excerpts = "", {}
    fields["_priority_quotes"] = excerpts
    fields["priority_evidence"] = evidence or None
    fields.pop("_awaiting_resolution", None)
    if store.software_problem(fields) != store.software_problem(previous):
        fields.pop("_guidance_steps", None)
        fields.pop("attempted_steps", None)
        fields.pop("source_ids", None)
    return fields


def _same_details(previous: dict, fields: dict) -> bool:
    return {key: previous.get(key) for key in EDITABLE_FIELDS} == {
        key: fields.get(key) for key in EDITABLE_FIELDS
    }


def _classify(state: IntakeState, runtime: Runtime[Context]):
    ctx = runtime.context
    work = ctx.work
    counters = ctx.step()
    if work.request.action == "cancel":
        cleaned = dict(state["fields"])
        cleaned.pop("_awaiting_resolution", None)
        cleaned.pop("_guidance_steps", None)
        return {**counters, "fields": cleaned, "outcome": "cancelled", "evidence_ids": [], "citations": []}
    if work.request.action == "resolution_feedback":
        return software.handle_resolution_feedback(state, work, counters)
    if work.counters["provider_attempts"]:
        # A crash after dispatch has an uncertain outcome. Do not spend again.
        return {**counters, "outcome": "interrupted"}
    options = {}
    if state["fields"].get("category") == Category.ACCESS:
        options["prior_application"] = state["fields"].get("application_name")
    result = ctx.model.extract(work.turn, work.request.text, history=work.history, **options)
    if result.outcome != "success":
        return {**counters, "outcome": result.outcome}
    proposal = result.value
    intent = proposal.parsed.intent
    if intent == Intent.OUT_OF_SCOPE:
        cleaned = dict(state["fields"])
        cleaned.pop("_awaiting_resolution", None)
        cleaned.pop("_guidance_steps", None)
        ctx.candidate = DraftCandidate(cleaned, state["gaps"], [])
        return {**counters, "fields": cleaned, "outcome": "out_of_scope", "evidence_ids": [], "citations": []}
    if intent == Intent.UNCLEAR:
        cleaned = dict(state["fields"])
        cleaned.pop("_awaiting_resolution", None)
        cleaned.pop("_guidance_steps", None)
        gaps = ["intent", *[gap for gap in state["gaps"] if gap != "intent"]]
        ctx.candidate = DraftCandidate(cleaned, gaps, [])
        return {**counters, "fields": cleaned, "outcome": "clarify", "gaps": gaps, "evidence_ids": [], "citations": []}
    fields = _merge(state["fields"], proposal, work)
    gaps = [
        key for key in REQUIRED[intent] if ("symptoms" if key == "symptom" else key) not in fields
    ]
    # Ask once about a partially supplied priority. Missing evidence stays unknown.
    priority_gaps = [key for key in PRIORITY_FIELDS if key not in fields]
    if not gaps and len(priority_gaps) == 1 and priority_gaps[0] not in state["gaps"]:
        gaps.extend(priority_gaps)
    if gaps:
        outcome = "clarify"
    elif work.request.action == "edit" and _same_details(state["fields"], fields):
        outcome = "clarify"
        gaps = ["edit"]
    elif intent == Intent.SOFTWARE:
        outcome = "software"
    else:
        outcome = "preview"
    # Both snapshots come from the owned draft and the validated extraction.
    problem = store.software_problem(fields)
    evidence_ids = (
        state["evidence_ids"]
        if problem is not None and problem == store.software_problem(state["fields"])
        else []
    )
    ctx.candidate = DraftCandidate(fields, gaps, evidence_ids)
    return {
        **counters,
        "fields": fields,
        "gaps": gaps,
        "evidence_ids": evidence_ids,
        "citations": [],
        "outcome": outcome,
    }


def _route(state: IntakeState):
    if state["outcome"] in {"clarify", "preview"}:
        return state["outcome"]
    if state["outcome"] in {"resolved", "escalation_offer", "guidance"}:
        return "persist"
    return "stop"


def _classify_route(state: IntakeState):
    if state["outcome"] == "software":
        return "software_support"
    if _tool_phase(state):
        return "select_tools"
    return _route(state)


def _tool_phase(state: IntakeState) -> Phase | None:
    if not state["fields"].get("category") or {"intent", "edit"}.intersection(state["gaps"]):
        return None
    return {"clarify": "intake", "preview": "planning"}.get(state["outcome"])


def _software_support(state: IntakeState, runtime: Runtime[Context]):
    return software.resolve_software_support(state, runtime.context)


def _select_tools(state: IntakeState, runtime: Runtime[Context]):
    ctx = runtime.context
    phase = _tool_phase(state)
    if phase is None:
        return {}
    counters = ctx.step()
    # Only a narrow projection of the validated draft goes into the model prompt.
    fields = state["fields"]
    description = {
        key: fields[key]
        for key in (
            "category",
            "product",
            "symptoms",
            "environment",
            "item",
            "quantity",
            "application_name",
            "level",
            "justification",
        )
        if key in fields
    }
    result = ctx.model.select_tool(
        ctx.work.turn,
        ctx.work.request.text,
        tools=schemas(phase),
        context={**description, "missing_fields": state["gaps"]},
        history=ctx.work.history,
        required=phase == "evidence",
    )
    updates = {**counters, "tool_note": ""}
    if result.outcome != "success" or not result.value.tool_calls:
        return updates
    updates.update(ctx.step())
    session = ToolSession(ctx.model, ctx.work.turn, fields, state["gaps"])
    execution = session.dispatch(phase, result.value)
    if isinstance(execution.value, RelatedResult) and execution.value.tickets:
        # Suggestions never merge tickets or change the draft.
        updates["tool_note"] = " Related tickets may exist in your ticket list."
    if isinstance(execution.value, ResourcesResult) and execution.value.choices:
        labels: dict[str, list[str]] = {}
        for choice in execution.value.choices:
            levels = labels.setdefault(choice.asset_tag or choice.name, [])
            if choice.level and choice.level not in levels:
                levels.append(choice.level)
        choices = ", ".join(
            f"{label} ({', '.join(level.replace('_', '-') for level in levels)})"
            if levels
            else label
            for label, levels in list(labels.items())[:3]
        )
        updates["tool_note"] = f" Available information for your request includes {choices}."
    # Classification already dropped incompatible references. An empty lookup adds none.
    evidence_ids = list(session.evidence) or state["evidence_ids"]
    ctx.candidate = DraftCandidate(fields, state["gaps"], evidence_ids)
    return {**updates, "tried_queries": session.queries, "evidence_ids": evidence_ids}


def _clarify(state: IntakeState, runtime: Runtime[Context]):
    counters = runtime.context.step()
    work = runtime.context.work
    old = work.draft.validated_fields if work.draft else {}
    fields = dict(state["fields"])
    progress = any(fields.get(k) != old.get(k) for k in fields if not k.startswith("_"))
    fields["_stalls"] = 0 if progress else old.get("_stalls", 0) + 1
    if fields["_stalls"] >= 3:
        return {
            **counters,
            "fields": fields,
            "outcome": "clarification_limit",
            "question": "Your draft is saved. Supply the remaining details when you are ready.",
        }
    return {
        **counters,
        "fields": fields,
        "question": QUESTIONS[state["gaps"][0]] + state.get("tool_note", ""),
    }


def _preview(state: IntakeState, runtime: Runtime[Context]):
    counters = runtime.context.step()
    fields = {**state["fields"], "_stalls": 0}
    view = store.preview(fields)
    summary = (
        f"{view.quantity} × {view.item}"
        if view.category == "equipment"
        else f"{view.level} access to {view.application_name}"
    )
    answer = (
        f"Review {summary} for {view.justification}. {view.priority} targets are "
        f"{view.response_hours} hours for response and {view.disposition_hours} hours for disposition. "
        "Confirm this version to submit, or edit the details." + state.get("tool_note", "")
    )
    return {**counters, "phase": "ready_to_submit", "fields": fields, "question": answer}


def _stop(state: IntakeState, runtime: Runtime[Context]):
    messages = {
        "out_of_scope": "This desk supports software help, equipment and application access only.",
        "cancelled": "Request cancelled. No ticket was created.",
        "deferred": "Your details are saved. Software guidance is not available yet.",
    }
    closed = state["outcome"] in {"out_of_scope", "cancelled"}
    return {
        **runtime.context.step(),
        "phase": "closed" if closed else "collecting",
        "question": messages.get(state["outcome"], RETRY),
    }


def _persist(state: IntakeState, runtime: Runtime[Context]):
    ctx = runtime.context
    # Charge a human wait before committing its displayed response.
    counters = ctx.step(2 if state["outcome"] in WAIT_OUTCOMES else 1)
    version = store.finish(
        ctx.engine,
        ctx.work,
        phase=state["phase"],
        fields=state["fields"],
        gaps=state["gaps"],
        answer=state["question"],
        outcome=state["outcome"],
        evidence_refs=state["evidence_ids"],
        citations=state.get("citations", []),
    )
    return {**counters, "draft_version": version}


def _reference(state):
    return {k: state[k] for k in ("conversation_id", "phase", "draft_version")}


def _wait(state: IntakeState, runtime: Runtime[Context]):
    turn_id = interrupt(_reference(state))
    ctx = runtime.context
    if turn_id != str(ctx.work.turn.turn_id):
        raise Conflict
    # Replace every checkpoint field with the newly authenticated database snapshot.
    return {**initial(ctx.work), **ctx.step()}


def build_intake_graph(saver):
    graph = StateGraph(IntakeState, context_schema=Context)
    graph.add_node("classify", _classify)
    graph.add_node("select_tools", _select_tools)
    graph.add_node("software_support", _software_support)
    graph.add_node("clarify", _clarify)
    graph.add_node("preview", _preview)
    graph.add_node("stop", _stop)
    graph.add_node("persist", _persist)
    graph.add_node("wait", _wait)
    graph.add_conditional_edges(
        START, lambda s: "wait" if s["outcome"] == "restore" else "classify"
    )
    graph.add_conditional_edges("classify", _classify_route)
    graph.add_conditional_edges("select_tools", _route)
    graph.add_edge("software_support", "persist")
    for node in ("clarify", "preview", "stop"):
        graph.add_edge(node, "persist")
    graph.add_conditional_edges(
        "persist", lambda s: "wait" if s["outcome"] in WAIT_OUTCOMES else END
    )
    graph.add_edge("wait", "classify")
    return graph.compile(checkpointer=saver)


class Intake:
    def __init__(self, database: Database, model: ModelAdapter, step_limit: int = 16):
        self.database = database
        self.model = model
        self.graph = build_intake_graph(database.saver)
        self.step_limit = min(16, step_limit)

    def run(self, turn: Turn, request: store.TurnRequest):
        started = monotonic()
        seconds = self.model.settings.turn_seconds if self.model.settings else 45
        deadline = datetime.now(UTC) + timedelta(seconds=seconds)
        engine = self.database.engine
        if request.turn_id != turn.turn_id:
            raise Conflict
        get_latest_draft(engine, turn.actor, turn.conversation_id)
        with graph_lock(self.database, f"intake/{turn.conversation_id}") as config:
            work = store.admit(engine, turn, request, deadline)
            ctx = Context(engine, self.model, work, self.step_limit)
            try:
                self._invoke(config, ctx)
            except (Conflict, Inaccessible):
                raise
            except Exception as exc:  # noqa: BLE001 - never expose provider or saver diagnostics
                reason = (
                    str(exc)
                    if isinstance(exc, Blocked) and str(exc) in {"step_limit", "deadline"}
                    else "interrupted"
                )
                report("intake", reason, turn.correlation_id, started)
                if not work.replay:
                    state = initial(work)
                    candidate = ctx.candidate or DraftCandidate(
                        state["fields"], state["gaps"], state["evidence_ids"]
                    )
                    store.finish(
                        engine,
                        work,
                        phase="collecting",
                        fields=candidate.fields,
                        gaps=candidate.gaps,
                        evidence_refs=candidate.evidence_ids,
                        answer=RETRY,
                        outcome=reason,
                        fallback=True,
                    )
            return store.read(engine, turn.actor, turn.conversation_id, turn.turn_id)

    def _invoke(self, config, ctx):
        work = ctx.work
        state = initial(work)
        if work.replay:
            if (
                not work.draft
                or work.draft.turn_id != work.turn.turn_id
                or work.draft.phase in {DraftPhase.CLOSED, DraftPhase.SUBMITTED}
            ):
                return
            saved = store.read(
                ctx.engine, work.turn.actor, work.turn.conversation_id, work.turn.turn_id
            )
            if saved.outcome not in WAIT_OUTCOMES:
                return
            state.update(outcome="restore", question=saved.messages[-1].text)
        snapshot = self.graph.get_state(config)
        if work.replay:
            if (
                waiting(snapshot, "wait", _reference(state))
                and snapshot.values.get("turn_id") == state["turn_id"]
                and snapshot.values.get("evidence_ids") == state["evidence_ids"]
            ):
                return
        else:
            expected = {
                "conversation_id": state["conversation_id"],
                "phase": work.request.phase.value,
                "draft_version": work.request.draft_version,
            }
            if waiting(snapshot, "wait", expected):
                state = Command(resume=str(work.turn.turn_id))
        self.graph.invoke(state, config, context=ctx, durability="sync")
