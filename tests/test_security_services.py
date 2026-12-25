import hashlib
import json
from types import SimpleNamespace

import pytest

from behappy.ai_service import AiServiceError, ask_strategy_assistant
from behappy.audit import append_audit
from behappy.logging_setup import JsonFormatter, _redact


class FakeResponse:
    status_code = 200

    def json(self):
        return {"output_text": "Paper-only strategy guidance."}


class FakeHttpClient:
    last_request = None

    def __init__(self, *, timeout):
        assert timeout == 30

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def post(self, url, *, headers, json):
        self.__class__.last_request = {
            "url": url,
            "headers": headers,
            "json": json,
        }
        return FakeResponse()


@pytest.mark.asyncio
async def test_ai_request_is_capped_private_and_has_no_trading_tools(monkeypatch):
    monkeypatch.setattr("behappy.ai_service.httpx.AsyncClient", FakeHttpClient)
    answer = await ask_strategy_assistant(
        api_key="local-test-key",
        model="gpt-5.6-luna",
        question="Explain RSI risk.",
        user_id="owner-user-id",
        max_output_tokens=500,
    )
    request = FakeHttpClient.last_request
    assert answer == "Paper-only strategy guidance."
    assert request["url"] == "https://api.openai.com/v1/responses"
    assert request["json"]["reasoning"] == {"effort": "low"}
    assert request["json"]["max_output_tokens"] == 500
    assert request["json"]["safety_identifier"] == hashlib.sha256(
        b"owner-user-id"
    ).hexdigest()[:32]
    assert "tools" not in request["json"]
    assert "paper-only" in request["json"]["instructions"]


@pytest.mark.asyncio
async def test_ai_requires_server_side_key():
    with pytest.raises(AiServiceError, match="not configured"):
        await ask_strategy_assistant(
            api_key="",
            model="gpt-5.6-luna",
            question="Explain RSI risk.",
            user_id="owner-user-id",
            max_output_tokens=500,
        )


class FakeAuditEvents:
    def __init__(self):
        self.items = []

    async def find_one(self, *, sort):
        assert sort == [("created_at", -1)]
        return self.items[-1] if self.items else None

    async def insert_one(self, payload):
        self.items.append(dict(payload))
        return SimpleNamespace(inserted_id=payload["id"])


@pytest.mark.asyncio
async def test_audit_events_redact_secrets_and_form_hash_chain():
    events = FakeAuditEvents()
    database = SimpleNamespace(audit_events=events)
    first = await append_audit(
        database,
        user_id="owner",
        event="auth.login",
        details={"password": "never-store", "source": "android"},
    )
    second = await append_audit(
        database,
        user_id="owner",
        event="dhan.order_preview",
        details={"pin": "1234", "preview_id": "preview-1"},
    )
    assert first["details"] == {"source": "android"}
    assert second["details"] == {"preview_id": "preview-1"}
    assert second["previous_hash"] == first["hash"]
    assert len(first["hash"]) == 64
    assert len(second["hash"]) == 64


def test_structured_logs_redact_sensitive_values():
    message = "authorization: Bearer-secret password=hidden api_key:abc123"
    redacted = _redact(message)
    assert "Bearer-secret" not in redacted
    assert "hidden" not in redacted
    assert "abc123" not in redacted
    record = SimpleNamespace(
        levelname="INFO",
        name="behappy",
        getMessage=lambda: message,
        exc_info=None,
    )
    payload = json.loads(JsonFormatter().format(record))
    assert payload["level"] == "INFO"
    assert payload["message"].count("[REDACTED]") == 3
