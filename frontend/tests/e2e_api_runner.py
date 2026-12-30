"""Test-only FastAPI launcher with mocked OpenAI transport for T10 browser E2E tests."""

import json
import os
import secrets
import sys
from contextlib import asynccontextmanager

import httpx2
import uvicorn

from app.ai.adapter import ModelAdapter
from app.ai.intake import Intake
from app.config import ModelSettings
from app.main import create_app


def _mock_model_response(request: httpx2.Request) -> httpx2.Response:
    """Return deterministic structured IntakeResult responses with zero external API calls."""
    body = json.loads(request.content.decode("utf-8"))
    human_payload = json.loads(body["messages"][-1]["content"])
    messages = [m.lower() for m in human_payload.get("requester_messages", [])]
    combined = " ".join(messages)
    latest = messages[-1] if messages else ""

    fields = {
        "intent": "equipment_request",
        "product": None,
        "symptom": None,
        "environment": None,
        "item": "headset" if "headset" in combined else None,
        "quantity": None,
        "application_name": None,
        "level": None,
        "justification": "customer calls" if "customer calls" in combined else None,
        "reported_impact": None,
        "reported_urgency": None,
        "priority_evidence": None,
        "missing_fields": [],
    }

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
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(fields),
                    },
                }
            ],
            "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
        },
    )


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
