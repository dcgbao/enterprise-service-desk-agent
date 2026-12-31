"""One synchronous LangChain call, with no automatic retries or business callbacks."""

import json
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from threading import BoundedSemaphore, Lock
from time import monotonic

import httpx2
import openai
from langchain_core.globals import get_debug, get_verbose
from langchain_core.messages import AIMessage
from langsmith import tracing_context
from pydantic import ValidationError

from app.ai.contracts import CompatibilityProbe, Contract
from app.ai.limits import Blocked
from app.config import OPENAI_ENDPOINT, ModelSettings


@dataclass(frozen=True)
class Reply:
    outcome: str
    value: object = field(default=None, repr=False)
    inputs: int | None = None
    outputs: int | None = None
    dispatched: bool = False


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate keys")
    return result


def _structured(response, schema):
    raw = response["raw"]
    if not isinstance(raw, AIMessage):
        raise TypeError("Expected chat message")
    if (
        raw.additional_kwargs.get("refusal")
        or raw.response_metadata.get("finish_reason") == "content_filter"
    ):
        return "refusal", None
    if (
        raw.response_metadata.get("finish_reason") != "stop"
        or raw.tool_calls
        or raw.invalid_tool_calls
        or raw.additional_kwargs.get("function_call")
        or response["parsing_error"] is not None
        or not isinstance(raw.content, str)
    ):
        return "invalid_output", None
    # Do not accept partial JSON repairs, duplicate keys or type coercion by an upstream parser.
    json.loads(raw.content, object_pairs_hook=_unique)
    parsed = schema.model_validate_json(raw.content, strict=True)
    if parsed != response["parsed"]:
        return "invalid_output", None
    return "success", parsed


def _probe(message: AIMessage):
    finish = message.response_metadata.get("finish_reason")
    if finish == "content_filter" or message.additional_kwargs.get("refusal"):
        return "refusal", None
    if (
        finish not in {"tool_calls", "stop"}
        or message.additional_kwargs.get("function_call")
        or message.invalid_tool_calls
        or len(message.tool_calls) != 1
        or message.content
    ):
        return "invalid_output", None
    call = message.tool_calls[0]
    if (
        call["name"] != CompatibilityProbe.__name__
        or not isinstance(call.get("id"), str)
        or not call["id"].strip()
    ):
        return "invalid_output", None
    CompatibilityProbe.model_validate(call["args"], strict=True)
    return "success", True


class _Dispatch:
    """Serialize the last pre-send check with cancellation by the waiting thread."""

    def __init__(self):
        self.lock = Lock()
        self.cancelled = False
        self.submitted = False
        self.client = None

    def start(self, client, expires):
        with self.lock:
            remaining = expires - monotonic()
            if self.cancelled or self.client is not None or remaining <= 0:
                raise TimeoutError
            self.client = client
            return remaining

    def cancel(self):
        with self.lock:
            self.cancelled = True
            client = self.client
        if client is not None:
            # Close this attempt's pool to interrupt I/O. The worker also closes it on exit.
            with suppress(OSError, RuntimeError, httpx2.HTTPError):
                client.close()


def validate_native(message: AIMessage, tools, required: bool = False):
    """Validate the native envelope and strict arguments without dispatching anything."""
    if not isinstance(message, AIMessage) or message.invalid_tool_calls:
        raise ValueError("Invalid tool response")
    finish = message.response_metadata.get("finish_reason")
    if finish == "content_filter" or message.additional_kwargs.get("refusal"):
        return "refusal", None
    if message.additional_kwargs.get("function_call"):
        raise ValueError("Unexpected legacy call")
    calls = message.tool_calls
    if not calls and finish == "stop" and not required:
        return "success", message
    if finish not in {"stop", "tool_calls"} or len(calls) != 1:
        raise ValueError("Expected one native call")
    call = calls[0]
    call_id = call.get("id")
    if (
        not isinstance(call_id, str)
        or not 1 <= len(call_id) <= 128
        or not all(33 <= ord(ch) <= 126 for ch in call_id)
    ):
        raise ValueError("Invalid call reference")
    by_name = {tool.__name__: tool for tool in tools}
    by_name[call["name"]].model_validate(call["args"], strict=True)
    return "success", message


def valid_vector(vector, dimensions: int) -> bool:
    if not isinstance(vector, list) or len(vector) != dimensions:
        return False
    if not all(type(v) in (float, int) and abs(v) <= 1e19 for v in vector):
        return False
    # pgvector computes cosine with float32 values. Reject zero/underflow/overflow norms.
    return 1e-19 <= math.hypot(*vector) <= 1e19


def _invoke(
    settings: ModelSettings,
    schema: type[Contract] | None,
    payload,
    expires: float,
    transport: httpx2.MockTransport | None,
    dispatch: _Dispatch,
    tools: tuple = (),
    required: bool = False,
) -> Reply:
    chat_call = schema is not None or bool(tools)
    batch = not chat_call and isinstance(payload, tuple)
    expected_count = len(payload) if batch else 1
    inputs = outputs = None
    refused = False
    invalid_envelope = False

    def before(request):
        path = "/chat/completions" if chat_call else "/embeddings"
        if request.method != "POST" or str(request.url) != OPENAI_ENDPOINT + path:
            raise RuntimeError("Unexpected provider destination")
        remaining = dispatch.start(client, expires)
        request.extensions["timeout"] = httpx2.Timeout(remaining).as_dict()

    def capture(response):
        # Embeddings discard usage and schema errors may occur before AIMessage exists.
        # Retain only integer counters from the response, never its contents.
        nonlocal inputs, outputs, invalid_envelope, refused
        if response.status_code == 400:
            response.read()
            with suppress(ValueError, AttributeError):
                refused = response.json().get("error", {}).get("code") in (
                    "content_filter",
                    "content_policy_violation",
                )
        if response.is_success:
            response.read()
            invalid_envelope = True
            body = json.loads(response.content, object_pairs_hook=_unique)
            expected = settings.chat_model if chat_call else settings.embedding_model
            if body.get("model") != expected:
                raise ValueError("Unexpected model")
            usage = body.get("usage") or {}
            if isinstance(usage, dict):
                i = usage.get("prompt_tokens")
                o = usage.get("completion_tokens") if chat_call else 0
                if type(i) is int and 0 < i <= 1_000_000:
                    inputs = i
                if type(o) is int and 0 <= o <= 1_000_000:
                    outputs = o
                total = usage.get("total_tokens")
                if (
                    inputs is not None
                    and outputs is not None
                    and total is not None
                    and (type(total) is not int or total != inputs + outputs)
                ):
                    inputs = outputs = None
            entries = body.get("choices" if chat_call else "data")
            if not isinstance(entries, list) or len(entries) != expected_count:
                raise ValueError("Unexpected response count")
            if chat_call:
                choice = entries[0]
                message = choice.get("message") or {}
                # Classify filters before the SDK tries to parse a partial completion.
                refused = choice.get("finish_reason") == "content_filter" or bool(
                    message.get("refusal")
                )
            elif any(
                type(entry.get("index")) is not int
                or entry["index"] != index
                or (
                    isinstance(entry.get("embedding"), list)
                    and not valid_vector(entry["embedding"], settings.embedding_dimensions)
                )
                for index, entry in enumerate(entries)
            ):
                raise ValueError("Invalid embedding entries")
            if refused:
                raise ValueError("Refused")
            if schema is CompatibilityProbe or (tools and message.get("tool_calls")):
                calls = message.get("tool_calls")
                if (
                    not isinstance(calls, list)
                    or len(calls) != 1
                    or calls[0].get("type") != "function"
                    or not isinstance(calls[0].get("id"), str)
                    or not calls[0]["id"].strip()
                    or message.get("role") != "assistant"
                ):
                    raise ValueError("Invalid tool response")
                # LangChain's JSON decoder would otherwise collapse duplicate argument keys.
                json.loads(calls[0]["function"]["arguments"], object_pairs_hook=_unique)
            invalid_envelope = False

    value = None
    try:
        timeout = expires - monotonic()
        if timeout <= 0:
            raise TimeoutError
        with (
            tracing_context(enabled=False),
            closing(
                httpx2.Client(
                    timeout=timeout,
                    trust_env=False,
                    follow_redirects=False,
                    transport=transport,
                    event_hooks={"request": [before], "response": [capture]},
                )
            ) as client,
        ):
            if not chat_call:
                embeddings = settings.embeddings(timeout, client)
                if batch:
                    vectors = embeddings.embed_documents(list(payload), chunk_size=expected_count)
                else:
                    vectors = [embeddings.embed_query(payload)]
                if len(vectors) != expected_count or not all(
                    valid_vector(vector, settings.embedding_dimensions) for vector in vectors
                ):
                    raise ValueError("Invalid embedding")
                outcome, value = "success", vectors if batch else vectors[0]
            elif tools:
                bound = settings.chat(timeout, client).bind_tools(
                    list(tools),
                    strict=True,
                    parallel_tool_calls=False,
                    tool_choice=tools[0].__name__ if required else "auto",
                )
                outcome, value = validate_native(bound.invoke(payload), tools, required)
            elif schema is CompatibilityProbe:
                bound = settings.chat(timeout, client).bind_tools(
                    [CompatibilityProbe],
                    strict=True,
                    tool_choice=CompatibilityProbe.__name__,
                    parallel_tool_calls=False,
                )
                outcome, value = _probe(bound.invoke(payload))
            else:
                structured = settings.chat(timeout, client).with_structured_output(
                    schema,
                    strict=True,
                    method=settings.structured_method,
                    include_raw=True,
                )
                outcome, value = _structured(structured.invoke(payload), schema)
    except (TimeoutError, openai.APITimeoutError, httpx2.TimeoutException):
        outcome = "timeout"
    except openai.RateLimitError:
        outcome = "rate_limit"
    except openai.ContentFilterFinishReasonError:
        outcome = "refusal"
    except (
        openai.LengthFinishReasonError,
        ValidationError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
    ):
        outcome = "invalid_output"
    except Exception:  # noqa: BLE001 - never propagate arbitrary provider diagnostics
        outcome = "invalid_output" if invalid_envelope else "provider_error"
    if (inputs or 0) > settings.model_input_tokens or (outputs or 0) > settings.chat_output_tokens:
        outcome = "token_limit"
    if refused:
        outcome = "refusal"
    return Reply(
        outcome,
        value if outcome == "success" else None,
        inputs,
        outputs,
        dispatch.client is not None,
    )


# Socket timeouts alone cannot bound a trickling response. Bound both waiting and
# outstanding workers. A late result is discarded and its reservation stays held.
_WORKERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="model")
_SLOTS = BoundedSemaphore(2)


@contextmanager
def capacity():
    """Admit before reserving money. Never recycle a slot while its worker is running."""
    if get_debug() or get_verbose():
        raise Blocked("unavailable")
    if not _SLOTS.acquire(blocking=False):
        raise Blocked("busy")
    dispatch = _Dispatch()
    try:
        yield dispatch
    finally:
        if not dispatch.submitted:
            _SLOTS.release()


def invoke(
    settings, schema, payload, deadline, transport=None, *, dispatch=None, tools=(), required=False
) -> Reply:
    if dispatch is not None:
        return _submit(settings, schema, payload, deadline, transport, dispatch, tools, required)
    try:
        with capacity() as slot:
            return _submit(settings, schema, payload, deadline, transport, slot, tools, required)
    except Blocked as stop:
        return Reply(str(stop))


def _submit(settings, schema, payload, deadline, transport, dispatch, tools, required) -> Reply:
    for name in ("openai", "httpx2", "httpcore2", "langchain_openai", "langchain_core"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    expires = min(deadline, monotonic() + settings.provider_timeout_seconds)
    try:
        future = _WORKERS.submit(
            _invoke, settings, schema, payload, expires, transport, dispatch, tools, required
        )
    except RuntimeError:
        return Reply("provider_error")
    dispatch.submitted = True
    future.add_done_callback(lambda _: _SLOTS.release())
    try:
        return future.result(timeout=max(0, expires - monotonic()))
    except TimeoutError:
        dispatch.cancel()
        future.cancel()
        return Reply("timeout", dispatched=dispatch.client is not None)
