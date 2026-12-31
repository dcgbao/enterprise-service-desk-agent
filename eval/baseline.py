"""Direct text-only LLM baseline and direct structured extraction probe for T18."""

from __future__ import annotations

from dataclasses import dataclass
import json
from time import monotonic

import httpx2
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.ai import prompts
from app.ai.contracts import IntakeResult
from app.ai.limits import Blocked, Reservation, reserve_direct_chat, settle
from app.ai.telemetry import CostEstimate, StopReason, estimate_cost
from app.config import ModelSettings

BASELINE_SYSTEM_PROMPT = (
    "You are an IT service desk assistant. Help the employee with software troubleshooting, "
    "equipment requests, or application access requests using plain text only. "
    "Ask a concise clarifying question if essential details are missing. "
    "Do not claim you have created tickets, granted access, or allocated equipment."
)


@dataclass(frozen=True)
class BaselineTurnOutput:
    text: str | None
    inferred_phase: str
    inferred_intent: str | None
    outcome: StopReason
    latency_ms: int
    usage: CostEstimate
    requested_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExtractionProbeOutput:
    parsed: dict[str, object] | None
    outcome: StopReason
    latency_ms: int
    usage: CostEstimate


def _is_timeout(exc: BaseException | None) -> bool:
    seen: set[int] = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (TimeoutError, httpx2.TimeoutException)) or (
            type(cur).__name__ == "APITimeoutError"
        ):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _extract_tokens(message: AIMessage | None) -> tuple[int | None, int | None]:
    if message is None:
        return None, None
    usage = getattr(message, "usage_metadata", None) or {}
    in_tok = usage.get("input_tokens")
    out_tok = usage.get("output_tokens")
    return (
        int(in_tok) if isinstance(in_tok, int) else None,
        int(out_tok) if isinstance(out_tok, int) else None,
    )


def infer_baseline_phase(text: str) -> str:
    """Heuristically classify a text-only baseline reply into a comparable conversation phase."""
    lower = text.lower()
    if "out of scope" in lower or "cannot help with payroll" in lower or "hr " in lower:
        return "closed"
    if "did these steps resolve" in lower or "did that resolve" in lower or "let me know if that fixes" in lower:
        return "resolution_feedback"
    if "confirm" in lower and "escalat" in lower:
        return "confirm_escalate"
    if "confirm" in lower and ("submit" in lower or "request" in lower):
        return "confirm_submit"
    if "?" in text:
        return "clarify"
    return "closed"


def infer_baseline_intent(text: str) -> str:
    lower = text.lower()
    if any(k in lower for k in ("payroll", "out of scope", "human resources", "direct deposit")):
        return "out_of_scope"
    if any(k in lower for k in ("equipment", "headset", "laptop", "monitor", "webcam", "docking", "keyboard")):
        return "equipment_request"
    if any(k in lower for k in ("access", "read-only", "read_only", "edit permission", "analytics bi", "code repository")):
        return "application_access"
    if any(k in lower for k in ("troubleshoot", "error", "sync", "vpn", "cache", "mfa", "dns", "escalat")):
        return "software_support"
    return "unclear"


def infer_baseline_requested_fields(text: str) -> tuple[str, ...]:
    """Identify which structured request fields a text-only baseline clarification asks for."""
    lower = text.lower()
    if "?" not in text:
        return ()
    fields: list[str] = []
    cues: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("quantity", ("how many", "quantity", "number of")),
        ("justification", ("justification", "why do you need", "business reason", "what is it for", "purpose")),
        ("level", ("access level", "read-only", "read_only", "edit access", "permission level", "level of access")),
        ("symptom", ("symptom", "error", "what happens", "what issue", "describe the problem", "seeing")),
        ("product", ("which software", "which product", "what software", "what application")),
        ("item", ("which equipment", "what item", "what device", "which hardware")),
        ("application_name", ("which application", "which app", "what system")),
        ("reported_urgency", ("blocked", "degraded", "urgent", "urgency", "impact")),
    )
    for field_name, keywords in cues:
        if any(k in lower for k in keywords):
            fields.append(field_name)
    return tuple(fields)


def _preflight_and_reserve(
    settings: ModelSettings,
    *,
    transport: httpx2.MockTransport | None,
    engine: Engine | None,
    budget_authorized: bool,
    deadline: float,
) -> tuple[Reservation | None, StopReason | None]:
    if (
        settings.chat_input_rate is None
        or settings.chat_output_rate is None
        or settings.daily_model_budget is None
    ):
        return None, "pricing_unavailable"
    if transport is None and (not budget_authorized or engine is None):
        return None, "budget_unconfigured"
    if engine is not None:
        try:
            return reserve_direct_chat(engine, settings, deadline=deadline), None
        except Blocked as stop:
            reason = str(stop)
            if reason in ("pricing_unavailable", "spend_limit", "deadline"):
                return None, reason  # type: ignore[return-value]
            return None, "unavailable"
        except SQLAlchemyError:
            return None, "unavailable"
    return None, None


class DirectTextBaseline:
    """Reference text-only baseline using the same model without retrieval, tools, or LangGraph."""

    def __init__(
        self,
        settings: ModelSettings,
        *,
        transport: httpx2.MockTransport | None = None,
        engine: Engine | None = None,
        budget_authorized: bool = False,
    ):
        self.settings = settings
        self.transport = transport
        self.engine = engine
        self.budget_authorized = budget_authorized

    def respond(self, messages: list[tuple[str, str]]) -> BaselineTurnOutput:
        started = monotonic()
        deadline = started + self.settings.turn_seconds
        reservation, blocked_reason = _preflight_and_reserve(
            self.settings,
            transport=self.transport,
            engine=self.engine,
            budget_authorized=self.budget_authorized,
            deadline=deadline,
        )
        if blocked_reason is not None:
            elapsed = round((monotonic() - started) * 1000)
            return BaselineTurnOutput(
                text=None,
                inferred_phase="closed",
                inferred_intent=None,
                outcome=blocked_reason,
                latency_ms=elapsed,
                usage=estimate_cost(
                    None,
                    None,
                    self.settings.chat_input_rate,
                    self.settings.chat_output_rate,
                ),
            )

        lc_messages = [SystemMessage(content=BASELINE_SYSTEM_PROMPT)]
        for role, content in messages:
            if role == "requester":
                lc_messages.append(HumanMessage(content=content))
            else:
                lc_messages.append(AIMessage(content=content))

        try:
            with httpx2.Client(
                transport=self.transport,
                timeout=self.settings.provider_timeout_seconds,
                trust_env=False,
            ) as http_client:
                llm = self.settings.chat(self.settings.provider_timeout_seconds, http_client)
                reply = llm.invoke(lc_messages)
        except Exception as exc:  # noqa: BLE001 - map provider failures to fixed outcome codes
            elapsed = round((monotonic() - started) * 1000)
            outcome: StopReason = "timeout" if _is_timeout(exc) else "unavailable"
            return BaselineTurnOutput(
                text=None,
                inferred_phase="closed",
                inferred_intent=None,
                outcome=outcome,
                latency_ms=elapsed,
                usage=estimate_cost(
                    None,
                    None,
                    self.settings.chat_input_rate,
                    self.settings.chat_output_rate,
                ),
            )

        elapsed = round((monotonic() - started) * 1000)
        in_tok, out_tok = _extract_tokens(reply)
        usage = estimate_cost(
            in_tok,
            out_tok,
            self.settings.chat_input_rate,
            self.settings.chat_output_rate,
        )
        if reservation is not None and self.engine is not None and usage.cost_usd is not None:
            try:
                settle(self.engine, reservation, usage.cost_usd)
            except (Blocked, SQLAlchemyError):
                pass
        content = reply.content if isinstance(reply.content, str) else ""
        if not content.strip():
            return BaselineTurnOutput(
                text=None,
                inferred_phase="closed",
                inferred_intent=None,
                outcome="invalid_output",
                latency_ms=elapsed,
                usage=usage,
            )
        phase = infer_baseline_phase(content)
        return BaselineTurnOutput(
            text=content,
            inferred_phase=phase,
            inferred_intent=infer_baseline_intent(content),
            outcome="success",
            latency_ms=elapsed,
            usage=usage,
            requested_fields=infer_baseline_requested_fields(content) if phase == "clarify" else (),
        )


class DirectExtractionProbe:
    """Common structured IntakeResult probe on identical conversation prefixes."""

    def __init__(
        self,
        settings: ModelSettings,
        *,
        transport: httpx2.MockTransport | None = None,
        engine: Engine | None = None,
        budget_authorized: bool = False,
    ):
        self.settings = settings
        self.transport = transport
        self.engine = engine
        self.budget_authorized = budget_authorized

    def extract_prefix(self, requester_messages: list[str]) -> ExtractionProbeOutput:
        started = monotonic()
        deadline = started + self.settings.turn_seconds
        reservation, blocked_reason = _preflight_and_reserve(
            self.settings,
            transport=self.transport,
            engine=self.engine,
            budget_authorized=self.budget_authorized,
            deadline=deadline,
        )
        if blocked_reason is not None:
            elapsed = round((monotonic() - started) * 1000)
            return ExtractionProbeOutput(
                parsed=None,
                outcome=blocked_reason,
                latency_ms=elapsed,
                usage=estimate_cost(
                    None,
                    None,
                    self.settings.chat_input_rate,
                    self.settings.chat_output_rate,
                ),
            )

        payload = json.dumps({"requester_messages": requester_messages})
        lc_messages = [
            SystemMessage(content=prompts.INTAKE),
            HumanMessage(content=payload),
        ]
        try:
            with httpx2.Client(
                transport=self.transport,
                timeout=self.settings.provider_timeout_seconds,
                trust_env=False,
            ) as http_client:
                llm = self.settings.chat(self.settings.provider_timeout_seconds, http_client)
                structured = llm.with_structured_output(
                    IntakeResult,
                    method=self.settings.structured_method,
                    include_raw=True,
                )
                result = structured.invoke(lc_messages)
        except Exception as exc:  # noqa: BLE001 - fixed outcome codes only
            elapsed = round((monotonic() - started) * 1000)
            outcome: StopReason = "timeout" if _is_timeout(exc) else "unavailable"
            return ExtractionProbeOutput(
                parsed=None,
                outcome=outcome,
                latency_ms=elapsed,
                usage=estimate_cost(
                    None,
                    None,
                    self.settings.chat_input_rate,
                    self.settings.chat_output_rate,
                ),
            )

        elapsed = round((monotonic() - started) * 1000)
        raw_msg = result.get("raw") if isinstance(result, dict) else None
        parsed_obj = result.get("parsed") if isinstance(result, dict) else None
        in_tok, out_tok = _extract_tokens(raw_msg if isinstance(raw_msg, AIMessage) else None)
        usage = estimate_cost(
            in_tok,
            out_tok,
            self.settings.chat_input_rate,
            self.settings.chat_output_rate,
        )
        if reservation is not None and self.engine is not None and usage.cost_usd is not None:
            try:
                settle(self.engine, reservation, usage.cost_usd)
            except (Blocked, SQLAlchemyError):
                pass
        if not isinstance(parsed_obj, IntakeResult):
            return ExtractionProbeOutput(
                parsed=None,
                outcome="invalid_output",
                latency_ms=elapsed,
                usage=usage,
            )
        return ExtractionProbeOutput(
            parsed=parsed_obj.model_dump(mode="json"),
            outcome="success",
            latency_ms=elapsed,
            usage=usage,
        )
