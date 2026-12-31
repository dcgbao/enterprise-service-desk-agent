"""Grounded software troubleshooting, bounded refinement, resolution feedback, and escalation."""

from app.ai.contracts import GroundedAnswer
from app.ai.limits import Blocked
from app.ai.tools import PolicyResult, ToolSession, schemas
from app.retrieval.search import Passage
from app.services import conversations as store
from app.services.intake import MAX_LIST_ITEMS, MAX_TEXT_LENGTH

MAX_SOFTWARE_SEARCHES = 2
MAX_ESCALATION_SOURCES = 4


def _issue_text(fields: dict) -> str:
    parts = [
        f"Software product: {fields['product']}",
        f"Reported symptoms: {fields['symptoms']}",
    ]
    if fields.get("environment"):
        parts.append(f"Environment: {fields['environment']}")
    return "\n".join(parts)


def _software_context(fields: dict, gaps: list[str], extra: dict | None = None) -> dict:
    context = {
        key: fields[key]
        for key in ("category", "product", "symptoms", "environment")
        if key in fields
    }
    context["missing_fields"] = list(gaps)
    if extra:
        context.update(extra)
    return context


def _merge_attempted_steps(existing: list[str], new_steps: list[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for step in (*existing, *new_steps):
        if not isinstance(step, str):
            continue
        cleaned = step.strip()
        if not cleaned or cleaned in seen:
            continue
        if len(cleaned) > MAX_TEXT_LENGTH:
            cleaned = cleaned[:MAX_TEXT_LENGTH].rstrip()
        seen.add(cleaned)
        merged.append(cleaned)
        if len(merged) >= MAX_LIST_ITEMS:
            break
    return merged


def format_guidance(
    answer: GroundedAnswer, passages: dict[str, Passage]
) -> tuple[str, list[str], list[str]]:
    """Format verified cited troubleshooting steps without dumping raw passage bodies."""
    cited_ids: list[str] = []
    instructions: list[str] = []
    lines = ["Based on internal troubleshooting guidance, try these steps:"]

    for index, step in enumerate(answer.steps, start=1):
        anchors: list[str] = []
        for citation in step.citations:
            passage = passages.get(citation.chunk_id)
            if passage is None:
                raise ValueError("Citation references an unauthorized or unretrieved passage")
            if citation.chunk_id not in cited_ids:
                cited_ids.append(citation.chunk_id)
            anchor = f"{passage.title} v{passage.version} — {passage.section}"
            if anchor not in anchors:
                anchors.append(anchor)
        instructions.append(step.instruction)
        lines.append(f"{index}. {step.instruction} [{'; '.join(anchors)}]")

    lines.append("Did these steps resolve the issue?")
    return "\n".join(lines), cited_ids, instructions


def format_escalation_offer(
    fields: dict,
    *,
    reason: str,
    attempted_steps: list[str],
    source_ids: list[str],
) -> str:
    """Format an explicit escalation preview without creating a ticket."""
    view = store.preview(fields)
    details = f"{view.product} ({view.symptoms})"
    if view.environment:
        details = f"{details} on {view.environment}"
    extras: list[str] = []
    if attempted_steps:
        extras.append(f"{len(attempted_steps)} attempted step(s) recorded")
    if source_ids:
        extras.append(f"{len(source_ids)} reference source(s) attached")
    detail_note = f" ({', '.join(extras)})" if extras else ""
    return (
        f"{reason} You can escalate this issue to IT Support: {details}{detail_note}. "
        f"{view.priority} targets are {view.response_hours} hours for response and "
        f"{view.disposition_hours} hours for disposition. "
        "Confirm this version to create an Open support ticket, edit the details, or cancel."
    )


def _escalation_result(
    fields: dict,
    counters: dict,
    *,
    reason: str,
    source_ids: list[str],
    attempted_steps: list[str] | None = None,
) -> dict:
    existing_attempted = fields.get("attempted_steps")
    merged_attempted = _merge_attempted_steps(
        existing_attempted if isinstance(existing_attempted, list) else [],
        attempted_steps or [],
    )
    cleaned_sources = list(dict.fromkeys(source_ids))[:MAX_ESCALATION_SOURCES]
    updated_fields = {
        **fields,
        "attempted_steps": merged_attempted,
        "source_ids": cleaned_sources,
        "_awaiting_resolution": False,
        "_stalls": 0,
    }
    updated_fields.pop("_guidance_steps", None)
    return {
        **counters,
        "phase": "ready_to_escalate",
        "outcome": "escalation_offer",
        "fields": updated_fields,
        "gaps": [],
        "evidence_ids": cleaned_sources,
        "citations": [],
        "question": format_escalation_offer(
            updated_fields,
            reason=reason,
            attempted_steps=merged_attempted,
            source_ids=cleaned_sources,
        ),
    }


def handle_resolution_feedback(state: dict, work: store.Work, counters: dict) -> dict:
    """Process explicit Requester feedback after grounded guidance."""
    fields = dict(state["fields"])
    guidance_steps = fields.pop("_guidance_steps", [])
    fields["_awaiting_resolution"] = False
    fields["_stalls"] = 0

    if work.request.resolved is True:
        fields.pop("attempted_steps", None)
        fields.pop("source_ids", None)
        return {
            **counters,
            "phase": "closed",
            "outcome": "resolved",
            "fields": fields,
            "gaps": [],
            "evidence_ids": [],
            "citations": [],
            "question": "Glad that resolved the issue. This conversation is closed and no ticket was created.",
        }

    return _escalation_result(
        fields,
        counters,
        reason="The troubleshooting steps did not resolve the issue.",
        source_ids=list(state["evidence_ids"]),
        attempted_steps=guidance_steps if isinstance(guidance_steps, list) else [],
    )


def _run_search(
    ctx,
    session: ToolSession,
    fields: dict,
    gaps: list[str],
    *,
    required: bool,
    extra_context: dict | None = None,
) -> tuple[str, list[Passage], dict]:
    """Run one native search_policy proposal + dispatch through ToolSession."""
    counters = ctx.step()
    selection = ctx.model.select_tool(
        ctx.work.turn,
        ctx.work.request.text,
        tools=schemas("evidence"),
        context=_software_context(fields, gaps, extra_context),
        history=ctx.work.history,
        required=required,
    )
    if selection.outcome in {"step_limit", "deadline"}:
        raise Blocked(selection.outcome)
    if selection.outcome != "success":
        return selection.outcome, [], counters
    if not selection.value or not selection.value.tool_calls:
        return "skipped", [], counters

    counters = ctx.step()
    execution = session.dispatch("evidence", selection.value)
    if execution.outcome in {"step_limit", "deadline"}:
        raise Blocked(execution.outcome)
    if execution.outcome != "success" or not isinstance(execution.value, PolicyResult):
        return execution.outcome, [], counters
    return "success", list(execution.value.passages), counters


def _run_grounding(
    ctx,
    fields: dict,
    passages: list[Passage],
) -> tuple[str, GroundedAnswer | None, dict]:
    counters = ctx.step()
    passage_map = {str(passage.chunk_id): passage.text for passage in passages[:4]}
    result = ctx.model.grounded_answer(ctx.work.turn, _issue_text(fields), passage_map)
    if result.outcome in {"step_limit", "deadline"}:
        raise Blocked(result.outcome)
    return result.outcome, result.value, counters


def resolve_software_support(state: dict, ctx) -> dict:
    """Execute bounded retrieval (max 2 searches, 1 refinement) and grounded answer assessment."""
    fields = dict(state["fields"])
    fields.pop("_awaiting_resolution", None)
    fields.pop("_guidance_steps", None)
    gaps = list(state["gaps"])
    session = ToolSession(ctx.model, ctx.work.turn, fields, gaps)
    assessed_ids: set[str] = set()
    counters: dict = {}

    # Initial mandatory evidence search.
    search_outcome, passages, counters = _run_search(
        ctx, session, fields, gaps, required=True
    )

    if search_outcome != "success":
        return _escalation_result(
            fields,
            counters,
            reason="I could not retrieve verified troubleshooting guidance right now.",
            source_ids=list(state["evidence_ids"]),
        )

    needs_refinement = False
    grounding_error = False

    if passages:
        assessed_ids.update(str(p.chunk_id) for p in passages)
        if ctx.candidate is not None:
            ctx.candidate = ctx.candidate.__class__(fields, gaps, list(session.evidence))
        ground_outcome, grounded, counters = _run_grounding(ctx, fields, passages)
        if ground_outcome == "success" and grounded is not None:
            if grounded.steps:
                try:
                    text, cited_ids, instructions = format_guidance(grounded, session.evidence)
                except ValueError:
                    grounding_error = True
                else:
                    updated_fields = {
                        **fields,
                        "_awaiting_resolution": True,
                        "_guidance_steps": instructions,
                        "_stalls": 0,
                    }
                    return {
                        **counters,
                        "phase": "collecting",
                        "outcome": "guidance",
                        "fields": updated_fields,
                        "gaps": [],
                        "tried_queries": list(session.queries),
                        "evidence_ids": cited_ids,
                        "citations": cited_ids,
                        "question": text,
                    }
            else:
                needs_refinement = True
        else:
            grounding_error = True
    else:
        needs_refinement = True

    # At most one distinct refinement search if initial retrieval/assessment found insufficient evidence.
    if (
        needs_refinement
        and not grounding_error
        and len(session.queries) < MAX_SOFTWARE_SEARCHES
    ):
        refine_outcome, refined_passages, counters = _run_search(
            ctx,
            session,
            fields,
            gaps,
            required=False,
            extra_context={
                "tried_queries": list(session.queries),
                "refinement_hint": (
                    "The previous search did not provide sufficient troubleshooting steps. "
                    "Propose one distinct refined query if useful, or skip."
                ),
            },
        )
        if refine_outcome == "success" and refined_passages:
            new_ids = {str(p.chunk_id) for p in refined_passages} - assessed_ids
            if new_ids:
                ground_outcome, grounded, counters = _run_grounding(ctx, fields, refined_passages)
                if ground_outcome == "success" and grounded is not None and grounded.steps:
                    try:
                        text, cited_ids, instructions = format_guidance(grounded, session.evidence)
                    except ValueError:
                        grounding_error = True
                    else:
                        updated_fields = {
                            **fields,
                            "_awaiting_resolution": True,
                            "_guidance_steps": instructions,
                            "_stalls": 0,
                        }
                        return {
                            **counters,
                            "phase": "collecting",
                            "outcome": "guidance",
                            "fields": updated_fields,
                            "gaps": [],
                            "tried_queries": list(session.queries),
                            "evidence_ids": cited_ids,
                            "citations": cited_ids,
                            "question": text,
                        }
                elif ground_outcome != "success":
                    grounding_error = True

    available_sources = list(session.evidence) or list(state["evidence_ids"])
    reason = (
        "Verified troubleshooting guidance could not be validated from the available documentation."
        if grounding_error
        else "I could not find sufficient verified internal documentation to resolve this issue."
    )
    escalation = _escalation_result(
        fields,
        counters,
        reason=reason,
        source_ids=available_sources,
    )
    escalation["tried_queries"] = list(session.queries)
    return escalation
