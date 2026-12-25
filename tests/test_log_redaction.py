"""Secrets must not reach the logs — including secrets that live in a URL.

Found on production 2026-07-31: the Telegram bot token was sitting in plaintext
in journald, logged by httpx at INFO on every `getUpdates` poll. The existing
redactor only matched labelled pairs like `token=...`, so a credential inside a
URL *path* was invisible to it. That bot is the trade-approval channel.

Tokens below are fabricated, structurally-shaped fakes — never real values.
"""
from __future__ import annotations

import logging

from behappy.logging_setup import JsonFormatter, _redact, configure_logging

FAKE_TG = "1234567890:AAFakeFakeFakeFakeFakeFakeFakeFakeFak"


def test_telegram_token_in_url_path_is_redacted():
    line = f"HTTP Request: POST https://api.telegram.org/bot{FAKE_TG}/getUpdates 200 OK"
    out = _redact(line)
    assert FAKE_TG not in out, "the Telegram bot token reached the log"
    assert "[REDACTED]" in out
    assert "api.telegram.org/bot" in out, "redaction destroyed the useful part of the line"


def test_telegram_token_redacted_for_every_method():
    for method in ("getUpdates", "sendMessage", "answerCallbackQuery"):
        out = _redact(f"https://api.telegram.org/bot{FAKE_TG}/{method}")
        assert FAKE_TG not in out


def test_url_userinfo_credentials_are_redacted():
    line = "connecting to mongodb+srv://appuser:sup3rs3cret@cluster0.mongodb.net/db"
    out = _redact(line)
    assert "sup3rs3cret" not in out
    assert "appuser" not in out


def test_query_string_secrets_are_redacted():
    for q in ("?token=abc123def456", "&api_key=zzzz9999", "?signature=deadbeefcafe"):
        out = _redact(f"https://example.com/v1/thing{q}&page=2")
        assert "abc123def456" not in out
        assert "zzzz9999" not in out
        assert "deadbeefcafe" not in out
        assert "page=2" in out, "redaction ate a harmless parameter"


def test_bearer_tokens_are_redacted():
    out = _redact("Authorization header was Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9")
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in out


def test_labelled_secrets_still_redacted():
    """The original behaviour must not regress."""
    assert "hunter2" not in _redact("password=hunter2")
    assert "sk-live-xyz" not in _redact('api_key: "sk-live-xyz"')


def test_ordinary_urls_are_untouched():
    line = "HTTP Request: GET https://api.kraken.com/0/public/Ticker?pair=XBTUSD 200 OK"
    assert _redact(line) == line, "a harmless URL was mangled"


def test_formatter_redacts_the_rendered_message():
    rec = logging.LogRecord(
        name="httpx", level=logging.INFO, pathname=__file__, lineno=1,
        msg="POST https://api.telegram.org/bot%s/sendMessage", args=(FAKE_TG,), exc_info=None,
    )
    assert FAKE_TG not in JsonFormatter().format(rec)


def test_httpx_is_quietened_so_urls_stop_being_logged():
    """Defence in depth — the redactor is the net, this stops the throw."""
    configure_logging()
    for noisy in ("httpx", "httpcore"):
        assert logging.getLogger(noisy).level >= logging.WARNING, (
            f"{noisy} still logs request URLs at INFO"
        )
    assert logging.getLogger().level == logging.INFO, "app logging was silenced too"
