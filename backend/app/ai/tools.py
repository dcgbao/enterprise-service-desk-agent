"""Phase-scoped native schemas and read-only dispatch for requester turns."""

import json
from dataclasses import dataclass, field
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from langchain_core.messages import AIMessage, ToolMessage
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.exc import SQLAlchemyError

from app.ai.adapter import ModelAdapter
from app.ai.contracts import REQUIRED, Intent, normalized, valid_text
from app.ai.limits import Blocked, Turn, bound_statement
from app.ai.provider import validate_native
from app.ai.runtime import report
from app.retrieval.search import Passage, search
from app.services import resources
from app.services.authorization import Inaccessible

Category = Literal["equipment", "software", "access"]
Phase = Literal["intake", "evidence", "planning"]
ChunkReference = Annotated[str, Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]
MAX_QUERY_CHARS = 500


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    @field_validator("query", "name", check_fields=False)
    @classmethod
    def bound_text(cls, text, info):
        limit = MAX_QUERY_CHARS if info.field_name == "query" else 200
        if text is not None and not valid_text(text, limit):
            raise ValueError("Invalid tool text")
        return text


# Class names are the public native function names.
class search_policy(ToolArguments):
    """Find up to four authorized policy passages for a software issue."""

    query: str = Field(description="Concise software symptom or policy query.")


class lookup_resources(ToolArguments):
    """Look up eligible catalog choices or the requester's own assets or grants."""

    kind: Literal["catalog", "assets", "grants"]
    name: str | None = Field(description="Exact resource name, or null to list choices.")


class find_related_tickets(ToolArguments):
    """Find the requester's nonterminal tickets matching the validated draft."""

    category: Category


class draft_action_plan(ToolArguments):
    """Propose next steps and list missing inputs for the validated draft."""

    purpose: Literal["troubleshoot", "escalate", "submit"]
    evidence_ids: list[ChunkReference] = Field(
        description="IDs from this turn's permitted search results, or an empty list."
    )

    @field_validator("evidence_ids")
    @classmethod
    def bound_evidence(cls, ids):
        if len(ids) > 4 or len(set(ids)) != len(ids):
            raise ValueError("Expected up to four distinct evidence IDs")
        return ids


class ResourceChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["asset", "grant", "equipment", "application"]
    name: str
    asset_tag: str | None
    level: Literal["read_only", "edit"] | None


class RelatedTicket(BaseModel):
    ticket_id: UUID
    status: str


class ProposedStep(BaseModel):
    instruction: str = Field(max_length=1000)
    evidence_ids: list[UUID] = Field(max_length=4)


class ActionPlan(BaseModel):
    purpose: Literal["troubleshoot", "escalate", "submit"]
    steps: list[ProposedStep] = Field(max_length=4)
    missing_inputs: list[str] = Field(max_length=12)


class PolicyResult(BaseModel):
    passages: list[Passage] = Field(max_length=4)


class ResourcesResult(BaseModel):
    choices: list[ResourceChoice] = Field(max_length=resources.RESOURCE_LIMIT)


class RelatedResult(BaseModel):
    tickets: list[RelatedTicket] = Field(max_length=resources.RELATED_LIMIT)


_PHASES = {
    "intake": (lookup_resources, find_related_tickets),
    "evidence": (search_policy,),
    "planning": (find_related_tickets, draft_action_plan),
}


def schemas(phase: Phase) -> tuple[type[ToolArguments], ...]:
    return _PHASES.get(phase, ())


@dataclass(frozen=True)
class DispatchResult:
    outcome: str
    message: ToolMessage | None = field(default=None, repr=False)
    value: BaseModel | None = field(default=None, repr=False)


@dataclass
class ToolSession:
    """Server-owned working state for one open turn and its validated draft."""

    adapter: ModelAdapter
    turn: Turn
    fields: dict = field(repr=False)
    gaps: list[str]
    queries: list[str] = field(default_factory=list, init=False, repr=False)
    evidence: dict[str, Passage] = field(default_factory=dict, init=False, repr=False)
    _ids: set[str] = field(default_factory=set, init=False, repr=False)
    _calls: set[tuple] = field(default_factory=set, init=False, repr=False)

    def dispatch(self, phase: Phase, message: AIMessage) -> DispatchResult:
        started = monotonic()
        allowed = schemas(phase)
        try:
            outcome, _ = validate_native(message, allowed)
        except (ValueError, KeyError, TypeError):
            report("tool_dispatch", "invalid_call", self.turn.correlation_id, started)
            return DispatchResult("invalid_call")
        if outcome != "success" or not message.tool_calls:
            return DispatchResult("skipped" if outcome == "success" else outcome)
        call = message.tool_calls[0]
        name, call_id = call["name"], call["id"]
        args = next(schema for schema in allowed if schema.__name__ == name).model_validate(
            call["args"], strict=True
        )
        try:
            value = self._execute(phase, args, call_id, started)
            payload = value.model_dump_json()
            result = DispatchResult(
                "success", ToolMessage(content=payload, name=name, tool_call_id=call_id), value
            )
        except Inaccessible:
            result = self._error(name, call_id, "inaccessible")
        except Blocked as stop:
            result = self._error(name, call_id, str(stop))
        except SQLAlchemyError as exc:
            reason = (
                "timeout"
                if getattr(getattr(exc, "orig", None), "sqlstate", None) == "57014"
                else "unavailable"
            )
            result = self._error(name, call_id, reason)
        except ValidationError:
            result = self._error(name, call_id, "unavailable")
        report(name, result.outcome, self.turn.correlation_id, started)
        return result

    @staticmethod
    def _error(name, call_id, outcome):
        return DispatchResult(
            outcome,
            ToolMessage(
                content=json.dumps({"outcome": outcome}),
                name=name,
                tool_call_id=call_id,
                status="error",
            ),
        )

    def _execute(self, phase, args, call_id, started):
        if call_id in self._ids:
            raise Blocked("duplicate_call")
        if len(self._ids) >= 5:
            raise Blocked("tool_limit")
        self._ids.add(call_id)
        category = self.fields.get("category")
        if category not in {"equipment", "access", "software"}:
            raise Blocked("out_of_phase")
        if isinstance(args, search_policy):
            if category != "software":
                raise Blocked("out_of_phase")
            query = normalized(args.query)
            if query.casefold() in self.queries:
                raise Blocked("duplicate_call")
            if len(self.queries) >= 2:
                raise Blocked("retrieval_limit")
            with self.adapter.engine.begin() as db:
                resources.requester_scope(db, self.turn, started + 3)
            self.queries.append(query.casefold())
            found = search(self.adapter, self.turn, query)
            if found.outcome != "success":
                raise Blocked(found.outcome)
            self.evidence.update((str(passage.chunk_id), passage) for passage in found.passages)
            return PolicyResult(passages=list(found.passages))

        if isinstance(args, lookup_resources) and not resources.allows_lookup(category, args.kind):
            raise Blocked("out_of_phase")
        signature = (phase, type(args), args.model_dump_json())
        if signature in self._calls:
            raise Blocked("duplicate_call")
        self._calls.add(signature)
        with self.adapter.engine.begin() as db:
            department, deadline = resources.requester_scope(db, self.turn, started + 3)
            bound_statement(db, deadline)
            if isinstance(args, lookup_resources):
                value = ResourcesResult(
                    choices=[
                        ResourceChoice.model_validate(row)
                        for row in resources.lookup(
                            db, self.turn, department, category, args.kind, args.name
                        )
                    ]
                )
            elif isinstance(args, find_related_tickets):
                if args.category != category:
                    raise Blocked("out_of_phase")
                value = RelatedResult(
                    tickets=[
                        RelatedTicket(ticket_id=ticket_id, status=status)
                        for ticket_id, status in resources.related(
                            db, self.turn, self.fields, category
                        )
                    ]
                )
            else:
                value = self._plan(args, category)
            if monotonic() >= deadline:
                raise Blocked("deadline")
            return value

    def _plan(self, args: draft_action_plan, category: Category) -> ActionPlan:
        if (args.purpose == "submit") != (category in {"equipment", "access"}):
            raise Blocked("out_of_phase")
        ids = args.evidence_ids
        if any(key not in self.evidence for key in ids):
            raise Blocked("invalid_evidence")
        intent = {
            "software": Intent.SOFTWARE,
            "equipment": Intent.EQUIPMENT,
            "access": Intent.ACCESS,
        }[category]
        missing = list(self.gaps)
        for key in REQUIRED[intent]:
            if key not in missing and not self.fields.get("symptoms" if key == "symptom" else key):
                missing.append(key)
        steps = []
        if args.purpose == "troubleshoot":
            if not ids:
                missing.append("evidence")
            elif not missing:
                steps = [
                    ProposedStep(
                        instruction="Review the cited passage for this software issue.",
                        evidence_ids=[UUID(key)],
                    )
                    for key in ids
                ]
        elif not missing:
            if category == "equipment":
                summary = f"Review the request for {self.fields['quantity']} × {self.fields['item']} before confirming."
            elif category == "access":
                summary = f"Review {self.fields['level']} access to {self.fields['application_name']} before confirming."
            else:
                summary = f"Review the reported {self.fields['product']} issue before confirming any escalation."
            steps = [ProposedStep(instruction=summary, evidence_ids=[UUID(key) for key in ids])]
        return ActionPlan(purpose=args.purpose, steps=steps, missing_inputs=missing)
