"""Synthetic HTTP responses for the pinned LangChain clients. No account required."""

import json
import secrets

from app.ai.contracts import IntakeResult
from app.config import ModelSettings


def config(**overrides):
    return ModelSettings(
        **{
            "openai_api_key": secrets.token_urlsafe(32),
            "chat_input_rate": "1",
            "chat_output_rate": "2",
            "embedding_input_rate": "0.1",
            "daily_model_budget": "1",
            "provider_retries": 1,
            "provider_attempts": 12,
            "chat_output_tokens": 1200,
            "model_input_tokens": 6000,
            "provider_timeout_seconds": 12,
            "turn_seconds": 45,
            "user_attempts_per_minute": 24,
            **overrides,
        }
    )


def intake(**fields):
    return {
        **dict.fromkeys(IntakeResult.model_fields),
        "intent": "equipment_request",
        "missing_fields": [],
        **fields,
    }


def chat(content, finish="stop", **kwargs):
    return {
        "id": "synthetic",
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
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }


def vector(size=1536):
    return {
        "object": "list",
        "model": "text-embedding-3-small",
        "data": [{"object": "embedding", "index": 0, "embedding": [0.1] * size}],
        "usage": {"prompt_tokens": 7, "total_tokens": 7},
    }


def native_chat(name, args, call_id="call_fixture", *, finish="tool_calls"):
    return chat(
        None,
        finish=finish,
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": args if isinstance(args, str) else json.dumps(args),
                },
            }
        ],
    )
