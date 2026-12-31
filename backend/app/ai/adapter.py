"""Server-side model boundary for an authenticated, already persisted intake turn."""

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from random import uniform
from time import monotonic, sleep
from uuid import UUID, uuid4

import httpx2
from langchain_core.messages import AIMessage
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.ai import prompts, provider
from app.ai.contracts import (
    CompatibilityProbe,
    GroundedAnswer,
    IntakeResult,
    valid_text,
)
from app.ai.limits import Blocked, Turn, reserve, reserve_ingestion, settle
from app.ai.prompts import RequesterText
from app.ai.tokens import embedding_token_count
from app.ai.validation import IntakeProposal, validate_intake
from app.config import ModelSettings
from app.services.authorization import Inaccessible

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
if not logger.hasHandlers():
    logger.addHandler(logging.StreamHandler())
    logger.propagate = False


@dataclass(frozen=True)
class IngestionBatch:
    """Operator work has no requester or intake turn."""

    correlation_id: UUID = field(default_factory=uuid4)


@dataclass(frozen=True)
class Attempt:
    node: str
    model: str
    prompt_version: str | None
    attempt: int
    retries: int
    turn_retries: int | None
    dispatched: bool
    duration_ms: int
    outcome: str
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: Decimal | None


@dataclass(frozen=True)
class Result[T]:
    outcome: str
    value: T | None = field(default=None, repr=False)
    attempts: tuple[Attempt, ...] = ()


class ModelAdapter:
    def __init__(
        self,
        engine: Engine,
        settings: ModelSettings | None,
        *,
        transport: httpx2.MockTransport | None = None,
    ):
        self.engine = engine
        self.settings = settings
        self.transport = transport

    def extract(
        self,
        turn: Turn,
        text: str,
        *,
        history: tuple[RequesterText, ...] = (),
        prior_application: str | None = None,
    ) -> Result[IntakeProposal]:
        """Classify and extract together. History must be owned Requester messages only."""
        return self._run(
            turn,
            "intake",
            text,
            IntakeResult,
            prompts.INTAKE,
            self.settings.intake_prompt_version if self.settings else None,
            history=history,
            prior_application=prior_application,
        )

    def grounded_answer(
        self, turn: Turn, text: str, passages: dict[str, str]
    ) -> Result[GroundedAnswer]:
        """Caller supplies already authorized passages. No retrieval or display here."""
        return self._run(
            turn,
            "grounding",
            text,
            GroundedAnswer,
            prompts.GROUNDING,
            self.settings.grounding_prompt_version if self.settings else None,
            passages=dict(passages),
        )

    def embed_query(self, turn: Turn, text: str) -> Result[list[float]]:
        return self._run(turn, "query", text, version="inapplicable")

    def embed_documents(
        self, batch: IngestionBatch, texts: tuple[str, ...]
    ) -> Result[list[list[float]]]:
        """One bounded, usage-accounted provider batch."""
        return self._run(batch, "ingestion", texts, version="inapplicable")

    def select_tool(
        self,
        turn: Turn,
        text: str,
        *,
        tools: tuple,
        context: dict,
        history: tuple[RequesterText, ...] = (),
        required: bool = False,
    ) -> Result[AIMessage]:
        if not tools or (required and len(tools) != 1):
            return Result("invalid_input")
        return self._run(
            turn,
            "tool_selection",
            text,
            instruction=prompts.TOOL_SELECTION,
            version="tools-v1",
            history=history,
            tools=tools,
            tool_context=context,
            required=required,
        )

    def probe_binding(self, turn: Turn) -> Result[bool]:
        """Compatibility check only. No dispatcher and no user-selected operation."""
        return self._run(turn, "probe", "ok", CompatibilityProbe, prompts.PROBE, "probe-v1")

    def _run(
        self,
        turn,
        node,
        text,
        schema=None,
        instruction=None,
        version=None,
        *,
        history=(),
        prior_application=None,
        passages=None,
        tools=(),
        tool_context=None,
        required=False,
    ):
        ingestion = isinstance(turn, IngestionBatch)
        settings = self.settings
        started = monotonic()
        attempts = []
        embedding = schema is None and not tools
        model = (
            (settings.embedding_model if embedding else settings.chat_model) if settings else None
        )

        def blocked(reason):
            event = {
                "timestamp": datetime.now(UTC).isoformat(),
                "correlation_id": str(turn.correlation_id),
                "node": node,
                "model": model,
                "prompt_version": version,
                "duration_ms": round((monotonic() - started) * 1000),
                "retries": sum(attempt.retries for attempt in attempts),
                "turn_retries": attempts[-1].turn_retries if attempts else None,
                "outcome": "blocked",
                "error_class": reason,
                "dispatched": False,
            }
            if reason == "inaccessible":
                event["actor_id"] = str(turn.actor.user_id)
            logger.warning(json.dumps(event))
            return Result(reason, attempts=tuple(attempts))

        if settings is None:
            return blocked("unconfigured")
        deadline = started + settings.turn_seconds
        if not settings.openai_api_key or not settings.openai_api_key.get_secret_value().strip():
            return blocked("unconfigured")
        payload = text
        if embedding:
            passages_to_embed = text if ingestion else (text,)
            char_limit = 24000 if ingestion else settings.message_chars
            if not passages_to_embed or not all(
                valid_text(passage, char_limit) for passage in passages_to_embed
            ):
                return blocked("invalid_input")
            try:
                if (
                    sum(
                        embedding_token_count(settings.embedding_model, passage)
                        for passage in passages_to_embed
                    )
                    > settings.model_input_tokens
                ):
                    return blocked("invalid_input")
            except (OSError, RuntimeError, KeyError):
                return blocked("unavailable")
        elif not valid_text(text, settings.message_chars):
            return blocked("invalid_input")
        else:
            try:
                payload, sources = prompts.prepare(
                    settings,
                    instruction,
                    schema,
                    RequesterText(turn.turn_id, text),
                    history,
                    passages,
                    tools=tools,
                    tool_context=tool_context,
                )
            except (ValueError, TypeError, AttributeError):
                return blocked("invalid_input")
            except (OSError, RuntimeError):
                return blocked("unavailable")

        for retry in range(min(settings.provider_retries + 1, settings.provider_attempts)):
            if retry:
                delay = uniform(0.05, 0.15)
                if monotonic() + delay >= deadline:
                    return blocked("deadline")
                sleep(delay)
            started = monotonic()
            if started >= deadline:
                return blocked("deadline")
            try:
                with provider.capacity() as dispatch:
                    if ingestion:
                        reservation = reserve_ingestion(
                            self.engine, settings, retry=retry, deadline=deadline
                        )
                    else:
                        reservation = reserve(
                            self.engine,
                            settings,
                            turn,
                            embedding=embedding,
                            retry=bool(retry),
                            deadline=deadline,
                        )
                    deadline = reservation.deadline
                    reply = provider.invoke(
                        settings,
                        schema,
                        payload,
                        deadline,
                        self.transport,
                        dispatch=dispatch,
                        tools=tools,
                        required=required,
                    )
            except Inaccessible:
                blocked("inaccessible")
                raise
            except Blocked as stop:
                return blocked(str(stop))
            except SQLAlchemyError:
                return blocked("unavailable")

            outcome, value = reply.outcome, reply.value
            cost = None
            try:
                if not reply.dispatched:
                    cost = Decimal(0)
                elif reply.inputs is not None and reply.outputs is not None:
                    cost = reservation.rates.cost(reply.inputs, reply.outputs)
                if cost is not None:
                    settle(self.engine, reservation, cost)
                if outcome == "success" and monotonic() < deadline:
                    if schema is IntakeResult:
                        value = validate_intake(
                            self.engine,
                            reservation.department,
                            value,
                            sources,
                            deadline=deadline,
                            prior_application=prior_application,
                        )
                    elif schema is GroundedAnswer:
                        value.check_sources(passages)
            except Blocked as stop:
                outcome = str(stop)
            except ValueError:
                outcome = "invalid_output"
            except SQLAlchemyError:
                outcome = "unavailable"
            if monotonic() >= deadline:
                outcome = "deadline"
            attempt = Attempt(
                node,
                model,
                version,
                reservation.attempt,
                retry,
                None if ingestion else reservation.retries,
                reply.dispatched,
                round((monotonic() - started) * 1000),
                outcome,
                reply.inputs,
                reply.outputs,
                cost,
            )
            attempts.append(attempt)
            logger.info(
                json.dumps(
                    {
                        **asdict(attempt),
                        "timestamp": datetime.now(UTC).isoformat(),
                        "correlation_id": str(turn.correlation_id),
                        "error_class": None if outcome == "success" else outcome,
                    },
                    default=str,
                )
            )
            if outcome == "success":
                return Result(outcome, value, tuple(attempts))
            if (
                not reply.dispatched
                or outcome not in {"timeout", "rate_limit", "invalid_output"}
                or reservation.retries >= settings.provider_retries
                or reservation.attempt >= settings.provider_attempts
            ):
                break
        return Result(outcome, attempts=tuple(attempts))
