from __future__ import annotations

import hashlib
from typing import Any

import httpx


class AiServiceError(RuntimeError):
    pass


async def ask_strategy_assistant(
    *,
    api_key: str,
    model: str,
    question: str,
    user_id: str,
    max_output_tokens: int,
) -> str:
    if not api_key:
        raise AiServiceError("OpenAI is not configured")
    payload: dict[str, Any] = {
        "model": model,
        "reasoning": {"effort": "low"},
        "max_output_tokens": max_output_tokens,
        "safety_identifier": hashlib.sha256(user_id.encode()).hexdigest()[:32],
        "instructions": (
            "You are BE-HAPPY's educational strategy assistant for an Indian retail trader. "
            "Be concise and risk-first. Never claim certainty, never provide personalized "
            "investment advice, never instruct the app to execute a trade, and clearly say "
            "that all bots are paper-only. Explain any relevant risk in plain English."
        ),
        "input": question,
    }
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            "https://api.openai.com/v1/responses",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
    if response.status_code >= 400:
        raise AiServiceError(f"OpenAI request failed ({response.status_code})")
    data = response.json()
    text = data.get("output_text")
    if text:
        return str(text).strip()
    chunks: list[str] = []
    for item in data.get("output", []):
        for content in item.get("content", []):
            if content.get("type") == "output_text" and content.get("text"):
                chunks.append(str(content["text"]))
    if not chunks:
        raise AiServiceError("OpenAI returned no answer")
    return "\n".join(chunks).strip()
