"""Test-only FastAPI launcher with mocked OpenAI transport for frontend browser E2E tests."""

import json
import os
import secrets
from contextlib import asynccontextmanager

import httpx2
import uvicorn

from app.ai.adapter import ModelAdapter
from app.ai.intake import Intake
from app.config import ModelSettings
from app.main import create_app


def _basis_vector(axis: int = 0, size: int = 1536) -> list[float]:
    vec = [0.0] * size
    vec[axis] = 1.0
    return vec


def _chat_json(content, *, finish="stop", **kwargs) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "e2e-mock",
            "created": 1,
            "model": "gpt-5.4-mini-2026-03-17",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": finish,
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(content) if isinstance(content, dict) else content,
                        **kwargs,
                    },
                }
            ],
            "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
        },
    )


def _mock_model_response(request: httpx2.Request) -> httpx2.Response:
    """Return deterministic structured/tool/embedding responses with zero external API calls."""
    if "/embeddings" in str(request.url):
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "model": "text-embedding-3-small",
                "data": [{"object": "embedding", "index": 0, "embedding": _basis_vector(0)}],
                "usage": {"prompt_tokens": 8, "total_tokens": 8},
            },
        )

    body = json.loads(request.content.decode("utf-8"))

    # Native tool selection calls include a "tools" array.
    if "tools" in body:
        tool_names = [t.get("function", {}).get("name") for t in body.get("tools", [])]
        if "search_policy" in tool_names:
            return _chat_json(
                None,
                finish="tool_calls",
                tool_calls=[
                    {
                        "id": "call_e2e_search",
                        "type": "function",
                        "function": {
                            "name": "search_policy",
                            "arguments": json.dumps({"query": "Desktop Sync Client SYNC-4018"}),
                        },
                    }
                ],
            )
        return _chat_json(None, finish="stop")

    human_payload = json.loads(body["messages"][-1]["content"])

    # GroundedAnswer requests include "passages" in the human payload (dict of chunk_id -> text).
    if "passages" in human_payload:
        passages = human_payload.get("passages") or {}
        if isinstance(passages, dict) and passages:
            chunk_id, text = next(iter(passages.items()))
            span = (
                "Diagnostics > Clear Session Cache"
                if "Diagnostics > Clear Session Cache" in text
                else text[:40]
            )
            return _chat_json(
                {
                    "steps": [
                        {
                            "instruction": "Sign out of Desktop Sync Client, select Diagnostics > Clear Session Cache, and sign back in.",
                            "citations": [{"chunk_id": chunk_id, "span": span}],
                        }
                    ]
                }
            )
        return _chat_json({"steps": []})

    raw_messages = human_payload.get("requester_messages", [])
    messages = [m.lower() for m in raw_messages]
    combined = " ".join(messages)
    latest = messages[-1] if messages else ""

    fields = {
        "intent": "equipment_request",
        "product": None,
        "symptom": None,
        "environment": None,
        "item": None,
        "quantity": None,
        "application_name": None,
        "level": None,
        "justification": None,
        "reported_impact": None,
        "reported_urgency": None,
        "priority_evidence": None,
        "missing_fields": [],
    }

    if "sync-4018" in combined or "desktop sync client" in combined:
        fields["intent"] = "software_support"
        fields["product"] = "Desktop Sync Client" if "desktop sync client" in combined else None
        fields["symptom"] = "SYNC-4018" if "sync-4018" in combined else None
        if "macos 15" in combined:
            fields["environment"] = "macOS 15"
        missing = []
        if fields["product"] is None:
            missing.append("product")
        if fields["symptom"] is None:
            missing.append("symptom")
        fields["missing_fields"] = missing
    elif "analytics portal" in combined:
        fields["intent"] = "application_access"
        fields["application_name"] = "Analytics Portal"
        if "edit" in latest:
            fields["level"] = "edit"
        elif "read_only" in combined or "read-only" in combined or "read only" in combined:
            fields["level"] = "read_only"
        if "quarterly reporting" in combined:
            fields["justification"] = "quarterly reporting"
        missing = []
        if fields["level"] is None:
            missing.append("level")
        if fields["justification"] is None:
            missing.append("justification")
        fields["missing_fields"] = missing
    else:
        fields["intent"] = "equipment_request"
        fields["item"] = "headset" if "headset" in combined else None
        if "daily customer calls" in latest:
            fields["justification"] = "daily customer calls"
        elif "customer calls" in combined:
            fields["justification"] = "customer calls"
        if "2" in latest or "two" in latest:
            fields["quantity"] = 2
        elif "1" in latest or "one" in latest:
            fields["quantity"] = 1
        elif "2" in combined or "two" in combined:
            fields["quantity"] = 2
        elif "1" in combined or "one" in combined:
            fields["quantity"] = 1

        if "team is blocked" in combined:
            fields["reported_impact"] = "team"
            fields["reported_urgency"] = "blocked"
            fields["priority_evidence"] = "our team is blocked"

        missing = []
        if fields["item"] is None:
            missing.append("item")
        if fields["quantity"] is None:
            missing.append("quantity")
        if fields["justification"] is None:
            missing.append("justification")
        fields["missing_fields"] = missing

    return _chat_json(fields)


def build_mocked_app():
    app = create_app()
    original_lifespan = app.router.lifespan_context
    mock_settings = ModelSettings(
        openai_api_key=secrets.token_urlsafe(32),
        chat_input_rate="0.75",
        chat_output_rate="4.50",
        embedding_input_rate="0.02",
        daily_model_budget="5.00",
    )
    mock_transport = httpx2.MockTransport(_mock_model_response)

    @asynccontextmanager
    async def patched_lifespan(inner_app):
        async with original_lifespan(inner_app):
            inner_app.state.intake = Intake(
                inner_app.state.database,
                ModelAdapter(
                    inner_app.state.database.engine,
                    mock_settings,
                    transport=mock_transport,
                ),
                inner_app.state.settings.graph_steps,
            )
            yield

    app.router.lifespan_context = patched_lifespan
    return app


if __name__ == "__main__":
    port = int(os.environ["E2E_API_PORT"])
    uvicorn.run(
        build_mocked_app(),
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
    )
